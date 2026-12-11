#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-3-Clause
# Copyright(c) 2026 Intel Corporation. All rights reserved.
"""
backend.py — Local (/dev/sof-dsp0 / debugfs) and Remote TCP Network
(sof_remote_server) backends, SOFZ wire decompressor, and TEL2/PMW2 binary
telemetry parsers for sof-top.
"""

import collections
import ctypes
import fcntl
import fnmatch
import math
import mmap
import os
import re
import shlex
import socket
import struct
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

import dsp_clocks

# -----------------------------------------------------------------------------
# Protocol & IOCTL Constants matching sof_remote_proto.h
# -----------------------------------------------------------------------------
SOF_NET_MAGIC = 0x534F4652
SOF_NET_VERSION = 1
SOF_NET_DEFAULT_PORT = 9998

SOF_NET_OP_FLAG_COMPRESSED = 0x8000
SOF_NET_OP_MASK = 0x7FFF
SOF_NET_COMP_MAGIC = 0x5A464F53  # 'SOFZ'

SOF_NET_OP_PING = 0x0000
SOF_NET_OP_GET_INFO = 0x0001
SOF_NET_OP_PM_CTL = 0x0002
SOF_NET_OP_IPC_TX = 0x0010
SOF_NET_OP_IPC_LARGE_CFG = 0x0011
SOF_NET_OP_WIN_INFO = 0x0020
SOF_NET_OP_WIN_READ = 0x0021
SOF_NET_OP_WIN_WRITE = 0x0022
SOF_NET_OP_WINSTREAM_IO = 0x0023
SOF_NET_OP_TELEM_SNAPSHOT = 0x0028
SOF_NET_OP_LLEXT_LOAD = 0x0030
SOF_NET_OP_SHELL_EXEC = 0x0040
SOF_NET_OP_PROBE_CTL = 0x0050
SOF_NET_OP_PCM_CTL = 0x0060
SOF_NET_OP_CARD_LIST = 0x0070
SOF_NET_OP_PCM_CAPS = 0x0071
SOF_NET_OP_DAPM_GRAPH = 0x0072
SOF_NET_OP_COMPR_CTL = 0x0073
SOF_NET_OP_KCTL_LIST = 0x0074
SOF_NET_OP_KCTL_GET = 0x0075
SOF_NET_OP_KCTL_SET = 0x0076
SOF_NET_OP_FS_MODULES = 0x0077

SOF_AUDIO_API_ALSA = 1
SOF_AUDIO_API_TINYALSA = 2
SOF_AUDIO_API_TINYCOMPRESS = 3

SOF_TELEM_FL_FW_REGS = 1 << 0
SOF_TELEM_FL_TELEM_SLOT = 1 << 1
SOF_TELEM_FL_PERF_WIN3 = 1 << 2
SOF_TELEM_FL_MEM_STATE_TLV = 1 << 3
SOF_TELEM_FL_PWR_STATE_TLV = 1 << 4
SOF_TELEM_FL_EXT_PERF_TLV = 1 << 5
SOF_TELEM_FL_MODULES_INFO_TLV = 1 << 6
SOF_TELEM_FL_SYS_HOST_STATS = 1 << 7
SOF_TELEM_FL_TEL2_SLOT = 1 << 8
SOF_TELEM_FL_PMW2_WIN3 = 1 << 9
SOF_TELEM_FL_HOT_ONLY = 1 << 10
SOF_TELEM_FL_COMPRESS = 1 << 14
SOF_TELEM_FL_WAKE_DSP = 1 << 15

SOF_PM_OP_QUERY = 0
SOF_PM_OP_WAKE_HOLD = 1
SOF_PM_OP_RELEASE_HOLD = 2
SOF_PM_OP_BOOT_DSP = 3
SOF_PM_OP_CORE_GET = 4
SOF_PM_OP_CORE_PUT = 5

SOF_PCM_OP_STATUS = 0
SOF_PCM_OP_START_TONE = 1
SOF_PCM_OP_STOP_TONE = 2
SOF_PCM_OP_PLAY_BUFFER = 3
SOF_PCM_OP_CAPTURE_BUFFER = 4

SOF_PROBE_OP_INIT = 1
SOF_PROBE_OP_DEINIT = 2
SOF_PROBE_OP_INFO_ACTIVE = 3
SOF_PROBE_OP_INFO_AVAILABLE = 4
SOF_PROBE_OP_POINTS_ADD = 5
SOF_PROBE_OP_POINTS_REMOVE = 6

# IPC4 BaseFW Large Config Parameter IDs
IPC4_MODULES_INFO_GET = 9
IPC4_MEMORY_STATE_INFO_GET = 14
IPC4_POWER_STATE_INFO_GET = 15
IPC4_LIBRARIES_INFO_GET = 16
IPC4_PERF_MEASUREMENTS_STATE = 17
IPC4_GLOBAL_PERF_DATA = 18
IPC4_EXTENDED_GLOBAL_PERF_DATA = 30

# Rimage / SOF Firmware Manifest & Module API Constants
SOF_MAN_FW_HEADER_LEN = 52
SOF_MAN_MODULE_SIZE = 116
SOF_MODULE_API_BUILD_INFO_FORMAT = 0x80000000
_UUID_BIN_RE = re.compile(
    r"^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}\.bin$"
)

# Debug Slot Types
SOF_CDEV_SLOT_UNUSED = 0x00000000
SOF_CDEV_SLOT_CRITICAL_LOG = 0x54524300
SOF_CDEV_SLOT_DEBUG_LOG = 0x474F4C00
SOF_CDEV_SLOT_GDB_STUB = 0x42444700
SOF_CDEV_SLOT_TELEMETRY = 0x4C455400
SOF_CDEV_SLOT_BROKEN = 0x44414544
SOF_CDEV_SLOT_SHELL = 0x73686C6C
SOF_CDEV_SLOT_LLEXT_LOAD = 0x4C454C44

# Extended Telemetry v2 ("TEL2" & "PMW2") Constants
SOF_TEL_EXT_MAGIC = 0x324C4554  # "TEL2"
SOF_TEL_EXT_HDR_OFFSET = 0x0100
SOF_TEL_EXT_DEBUGFS_HDR_OFFSET = 0x00FC
SOF_TEL_OFF_HOT_LINE0 = 0x0140
SOF_TEL_OFF_GW_HOT = 0x0180
SOF_TEL_OFF_MEM_SEC = 0x0240
SOF_TEL_OFF_VREG_SEC = 0x0340
SOF_TEL_OFF_PPL_SEC = 0x0540
SOF_TEL_OFF_DAI_SEC = 0x06C0
SOF_TEL_OFF_THD_SEC = 0x07C0

SOF_TEL_MW3_MAGIC = 0x32574D50  # "PMW2"
SOF_TEL_MW3_MAX_COMP_ITEMS = 88
SOF_TEL_MW3_MAX_IO_ITEMS = 128
SOF_TEL_MW3_COMP_PERF_STRIDE = 48
SOF_TEL_MW3_MOD_HOT_OFFSET = 0x1080
SOF_TEL_MW3_MOD_COLD_OFFSET = 0x1200
SOF_TEL_MW3_IO_PERF_OFFSET = 0x1800
SOF_TEL_MW3_HDR_OFFSET = 0x1FC0

SOF_NET_TELEM_SNAPSHOT_V1_SIZE = 16356

HEAP_TYPE_NAMES = {
    0: "NONE",
    1: "SYS_HEAP (SRAM)",
    2: "SHARED_HEAP (SRAM)",
    3: "LL_MOD_HEAP (SRAM)",
    4: "L3_IMR (DRAM)",
    5: "DRV_BUF (SRAM)",
}

GW_TYPE_NAMES = {
    0: "NONE",
    1: "SSP/I2S",
    2: "DMIC",
    3: "ALH/SDW",
    4: "HDA",
    5: "HOST_DMA",
    6: "OTHER",
}

PPL_STATUS_NAMES = {
    0: "NOT_EXIST",
    1: "INIT",
    2: "READY",
    3: "SUSPEND",
    4: "PREPARE",
    5: "PAUSED",
    6: "ACTIVE",
    7: "PRE_ACTIVE",
}

FW_STATE_NAMES = {
    0: "NOT_STARTED",
    1: "BOOT_NEEDED",
    2: "BOOT_PREPARE",
    3: "BOOT_IN_PROGRESS",
    4: "BOOT_FAILED",
    5: "BOOT_READY",
    6: "BOOT_READY_FAILED",
    7: "BOOT_COMPLETE",
    8: "CRASHED",
}


def slot_type_name(stype: int) -> str:
    if stype == 0:
        return "UNUSED"
    if (stype & 0xFFFFFF00) == SOF_CDEV_SLOT_CRITICAL_LOG:
        return f"CRIT_LOG(C{stype & 0xFF})"
    if (stype & 0xFFFFFF00) == SOF_CDEV_SLOT_DEBUG_LOG:
        return f"DBG_LOG(C{stype & 0xFF})"
    if stype == SOF_CDEV_SLOT_TELEMETRY:
        return "TELEMETRY"
    if stype == SOF_CDEV_SLOT_GDB_STUB:
        return "GDB_STUB"
    if stype == SOF_CDEV_SLOT_SHELL:
        return "SHELL('shll')"
    if stype == SOF_CDEV_SLOT_LLEXT_LOAD:
        return "LLEXT('LELD')"
    if stype == SOF_CDEV_SLOT_BROKEN:
        return "DEAD/BROKEN"
    return f"0x{stype:08x}"


def sof_net_decompress(src: bytes) -> bytes:
    """Decompress a SOFZ ('SOFZ' magic) compressed network payload."""
    if len(src) < 8:
        return src
    magic, raw_size = struct.unpack_from("<II", src, 0)
    if magic != SOF_NET_COMP_MAGIC or raw_size > 16 * 1024 * 1024:
        return src

    dst = bytearray(raw_size)
    in_pos = 8
    out_pos = 0
    src_len = len(src)

    while in_pos < src_len and out_pos < raw_size:
        tok = src[in_pos]
        in_pos += 1
        tag = tok >> 6

        if tag == 0:
            zlen = tok
            if zlen == 0:
                if in_pos + 2 > src_len:
                    return b""
                zlen = src[in_pos] | (src[in_pos + 1] << 8)
                in_pos += 2
            if zlen == 0 or out_pos + zlen > raw_size:
                return b""
            out_pos += zlen
        elif tag == 1:
            llen = (tok & 0x3F) + 1
            if in_pos + llen > src_len or out_pos + llen > raw_size:
                return b""
            dst[out_pos : out_pos + llen] = src[in_pos : in_pos + llen]
            in_pos += llen
            out_pos += llen
        elif tag == 2:
            rlen = (tok & 0x3F) + 3
            if in_pos + 1 > src_len or out_pos + rlen > raw_size:
                return b""
            bval = src[in_pos]
            in_pos += 1
            dst[out_pos : out_pos + rlen] = bytes([bval]) * rlen
            out_pos += rlen
        else:
            mlen = (tok & 0x3F) + 4
            if in_pos + 2 > src_len:
                return b""
            dist = src[in_pos] | (src[in_pos + 1] << 8)
            in_pos += 2
            if dist == 0 or dist > out_pos or out_pos + mlen > raw_size:
                return b""
            mpos = out_pos - dist
            for k in range(mlen):
                dst[out_pos + k] = dst[mpos + k]
            out_pos += mlen

    return bytes(dst) if out_pos == raw_size else b""


# -----------------------------------------------------------------------------
# Structured Telemetry Models
# -----------------------------------------------------------------------------
@dataclass
class CoreTelemetry:
    core_id: int
    enabled: bool = False
    tick_count: int = 0
    ticks_per_sec: float = 0.0
    last_time_elapsed_cyc: int = 0
    max_time_elapsed_cyc: int = 0
    last_time_elapsed_us: float = 0.0
    max_time_elapsed_us: float = 0.0
    last_ccount: int = 0
    avg_kcps: int = 0
    peak_kcps: int = 0
    peak_4k_kcps: int = 0
    peak_8k_kcps: int = 0
    budget_kcps: int = 0
    cpu_load_pct: float = 0.0
    peak_load_pct: float = 0.0
    ll_overruns: int = 0
    dp_deadline_misses: int = 0
    active_ll_tasks: int = 0
    active_dp_tasks: int = 0
    active_ppl_count: int = 0


@dataclass
class ComponentPerfItem:
    resource_id: int
    module_id: int
    instance_id: int
    module_name: str
    core_id: int = 0
    power_mode: str = "LL"
    is_removed: bool = False
    avg_kcps: int = 0
    peak_kcps: int = 0
    iterations: int = 0
    total_cycles: int = 0
    restricted_peak_cycles: int = 0
    restricted_iterations: int = 0
    restricted_cycles: int = 0
    cpc_violations: int = 0
    xrun_count: int = 0
    heap_usage_bytes: int = 0
    heap_hwm_bytes: int = 0
    configured_cpc: int = 0


@dataclass
class IoPerfItem:
    resource_id: int
    power_mode: int
    perf_usage: int

    @property
    def utilization_kcps(self) -> int:
        return self.perf_usage


@dataclass
class SramSegmentState:
    name: str
    total_banks: int = 0
    powered_banks: int = 0
    gated_banks: int = 0
    free_phys_pages: int = 0
    total_phys_pages: int = 0
    bank_powered: List[bool] = field(default_factory=list)
    bank_alloc_mask: List[int] = field(default_factory=list)


def compute_sram_segment_metrics(seg: SramSegmentState, bank_kb: float) -> Tuple[float, float, float]:
    """Return (used_kb, powered_kb, total_kb) distinguishing page allocation from power gates."""
    tot_kb = float(seg.total_banks * bank_kb)
    pwr_kb = float(seg.powered_banks * bank_kb)
    if seg.total_phys_pages > 0 and seg.free_phys_pages <= seg.total_phys_pages:
        used_kb = max(0.0, float(seg.total_phys_pages - seg.free_phys_pages) * 4.0)
    else:
        used_kb = pwr_kb
    return used_kb, pwr_kb, tot_kb


@dataclass
class HeapTelemetry:
    heap_type: int
    name: str
    is_dram: bool = False
    total_bytes: int = 0
    allocated_bytes: int = 0
    free_bytes: int = 0
    max_allocated_bytes: int = 0
    alloc_fail_count: int = 0


@dataclass
class VmhBundleInfo:
    blk_sz_shift: int
    block_size_bytes: int
    total_blocks: int
    used_blocks: int
    max_blocks_or_oom: int


@dataclass
class FastGetInfo:
    active_entries: int = 0
    fail_count: int = 0
    total_sram_bytes: int = 0
    peak_sram_bytes: int = 0
    total_get_calls: int = 0


@dataclass
class VregionInfo:
    base_va: int
    total_pages: int
    use_count: int
    type_and_flags: int
    lifetime_size_bytes: int
    lifetime_used_bytes: int
    interim_alloc_bytes: int
    interim_free_kb: int
    lifetime_free_count: int


@dataclass
class VregionSectionInfo:
    total_pages: int = 0
    free_pages: int = 0
    min_free_pages: int = 0
    num_elems_in_use: int = 0
    alloc_fail_count: int = 0
    region_base_va: int = 0
    active_vregion_count: int = 0
    total_vregions_created: int = 0
    velems: List[Tuple[int, int]] = field(default_factory=list)
    vregions: List[VregionInfo] = field(default_factory=list)


@dataclass
class PipelineInfo:
    pipeline_id: int
    core: int
    priority: int
    status: int
    status_name: str
    comp_count: int
    attributes: int
    period_us: int
    sched_comp_id: int
    last_xrun_bytes: int
    xrun_count: int = 0


@dataclass
class GatewayInfo:
    slot_idx: int
    gw_type: int
    type_name: str
    index: int
    direction: int  # 0=playback/tx, 1=capture/rx
    dma_chan: int
    comp_id: int
    state: int
    group_id: int
    period_bytes: int
    dma_buf_size: int
    total_kb_or_frames: int = 0
    dma_buf_avail_bytes: int = 0
    xrun_or_skip_count: int = 0


@dataclass
class ThreadInfo:
    thread_id: int
    name: str
    core: int
    prio: int
    state: int
    cpu_load_pct: float
    stack_usage_pct: float
    flags: int
    stack_size_bytes: int
    total_exec_kcycles: int


@dataclass
class DspTaskItem:
    """Unified DSP Task entry for the User Edition Task List and Developer views."""
    task_id: str
    name: str
    task_type: str  # "LL Module", "DP Module", "RTOS Thread", "Pipeline", "Core Sched", "DAI Gateway"
    core_id: int
    status: str     # "RUNNING", "ACTIVE", "READY", "IDLE", "PAUSED", "XRUN!", "CPC_VIOL", "GATED"
    cpu_pct: float
    avg_kcps: int
    peak_kcps: int
    mem_used_kb: float
    mem_limit_kb: float
    mem_desc: str
    iterations: int
    xruns: int


@dataclass
class DebugSlotInfo:
    slot_index: int
    res_id: int
    slot_type: int
    type_name: str
    vma: int
    win_offset: int
    bar_offset: int
    size: int


@dataclass
class WindowInfo:
    win_id: int
    bar_offset: int
    size: int
    mapped: bool


@dataclass
class TelemetrySnapshot:
    timestamp: float = 0.0
    connected: bool = False
    platform: str = "unknown"
    fw_filename: str = ""
    fw_version: str = "0.0.0.0"
    ipc_type: int = 1
    fw_state: int = 0
    fw_state_name: str = "NOT_STARTED"
    dsp_power_state: int = 0
    pm_runtime_active: bool = False
    num_cores: int = 2
    enabled_cores_mask: int = 1
    dsp_clock_hz: int = dsp_clocks.DEFAULT_DSP_CLOCK_HZ
    dsp_clock_source: str = dsp_clocks.SRC_DEFAULT  # dsp_clocks.SRC_*
    pci_did: str = ""  # "VVVV:DDDD" when reported by the host
    active_pcm_streams: int = 0
    wire_bytes: int = 0
    raw_bytes: int = 0
    # Window 0 FW Regs
    fw_status: int = 0
    lec: int = 0
    fps: int = 0
    lnec: int = 0
    ltr: int = 0
    # Windows & Debug Slots
    windows: List[WindowInfo] = field(default_factory=list)
    debug_slots: List[DebugSlotInfo] = field(default_factory=list)
    # Cores, Components, Pipelines, Gateways, Threads, Unified Tasks
    cores: List[CoreTelemetry] = field(default_factory=list)
    components: List[ComponentPerfItem] = field(default_factory=list)
    io_perf_items: List[IoPerfItem] = field(default_factory=list)
    pipelines: List[PipelineInfo] = field(default_factory=list)
    gateways: List[GatewayInfo] = field(default_factory=list)
    threads: List[ThreadInfo] = field(default_factory=list)
    tasks: List[DspTaskItem] = field(default_factory=list)
    total_xrun_events: int = 0
    tel2_present: bool = False
    pmw2_present: bool = False
    tel2_seq: int = 0
    tel2_timestamp_us: int = 0
    # Memory State (SRAM + DRAM + Heaps + VMH + VRegions)
    hpsram: SramSegmentState = field(default_factory=lambda: SramSegmentState("HPSRAM"))
    lpsram: SramSegmentState = field(default_factory=lambda: SramSegmentState("LPSRAM"))
    heaps: List[HeapTelemetry] = field(default_factory=list)
    sram_used_kb: float = 0.0
    sram_powered_kb: float = 0.0
    sram_total_kb: float = 0.0
    dram_used_kb: float = 0.0
    dram_hwm_kb: float = 0.0
    dram_total_kb: float = 0.0
    heap_allocated_bytes: int = 0
    heap_free_bytes: int = 0
    heap_max_bytes: int = 0
    heap_total_bytes: int = 0
    vmh_region_size: int = 0
    vmh_bundle_count: int = 0
    vmh_oom_total: int = 0
    vmh_bundles: List[VmhBundleInfo] = field(default_factory=list)
    fast_get: FastGetInfo = field(default_factory=FastGetInfo)
    vregion_sec: VregionSectionInfo = field(default_factory=VregionSectionInfo)
    loaded_modules: Dict[int, str] = field(default_factory=dict)


# -----------------------------------------------------------------------------
# SOF Firmware Manifest ($AM1/$AME), LLEXT ELF & Module Inventory Parsers
# -----------------------------------------------------------------------------
def format_sof_uuid(raw16: bytes) -> str:
    """Format a 16-byte sof_man_uuid (<IHH8B) into canonical uppercase UUID string."""
    if len(raw16) < 16:
        return ""
    d1, d2, d3, *d4 = struct.unpack("<IHH8B", raw16[:16])
    return f"{d1:08X}-{d2:04X}-{d3:04X}-{d4[0]:02X}{d4[1]:02X}-{bytes(d4[2:]).hex().upper()}"


def decode_mod_type(type_bits: int) -> Dict[str, Any]:
    """Decode struct sof_man_module_type bitfield from manifest.h."""
    load_type = type_bits & 0xF
    auto_start = bool((type_bits >> 4) & 1)
    domain_ll = bool((type_bits >> 5) & 1)
    domain_dp = bool((type_bits >> 6) & 1)
    lib_code = bool((type_bits >> 7) & 1)
    user_mode = bool((type_bits >> 17) & 1)
    if domain_ll and domain_dp:
        domain = "LL+DP"
    elif domain_dp:
        domain = "DP"
    elif domain_ll:
        domain = "LL"
    else:
        domain = ""
    if load_type == 0:
        load_str = "builtin"
    elif load_type == 1:
        load_str = "loadable"
    else:
        load_str = f"type_{load_type}"
    return {
        "load_type": load_type,
        "load_type_str": load_str,
        "auto_start": auto_start,
        "domain_ll": domain_ll,
        "domain_dp": domain_dp,
        "domain": domain,
        "domain_bits": (1 if domain_ll else 0) | (2 if domain_dp else 0),
        "lib_code": lib_code,
        "user_mode": user_mode,
    }


def decode_mod_api_version(api_ver: int) -> str:
    """Decode union sof_module_api_version (10-bit major/middle/minor)."""
    maj = (api_ver >> 20) & 0x3FF
    mid = (api_ver >> 10) & 0x3FF
    min_v = api_ver & 0x3FF
    return f"{maj}.{mid}.{min_v}"


def _read_elf_section_headers(
    blob: bytes, elf_off: int
) -> Tuple[int, int, int, int, int]:
    """Parse 32/64-bit little-endian ELF section table header fields."""
    if elf_off + 64 > len(blob):
        return 0, 0, 0, 0, 0
    if blob[elf_off : elf_off + 4] != b"\x7fELF" or blob[elf_off + 5] != 1:
        return 0, 0, 0, 0, 0
    ei_class = blob[elf_off + 4]
    if ei_class == 1 and elf_off + 52 <= len(blob):
        e_shoff, e_ehsize, e_shentsize, e_shnum, e_shstrndx = struct.unpack_from(
            "<I4xH4xHHH", blob, elf_off + 32
        )
        if e_ehsize < 52 or e_shentsize < 40:
            return 0, 0, 0, 0, 0
        return 1, e_shoff, e_shentsize, e_shnum, e_shstrndx
    if ei_class == 2 and elf_off + 64 <= len(blob):
        e_shoff, e_ehsize, e_shentsize, e_shnum, e_shstrndx = struct.unpack_from(
            "<Q4xH4xHHH", blob, elf_off + 40
        )
        if e_ehsize < 64 or e_shentsize < 64:
            return 0, 0, 0, 0, 0
        return 2, e_shoff, e_shentsize, e_shnum, e_shstrndx
    return 0, 0, 0, 0, 0


def parse_llext_mod_buildinfo(
    blob: bytes, elf_start_hint: int = 0
) -> Optional[Tuple[int, str]]:
    """Extract (raw_api_ver, 'maj.mid.min') from .mod_buildinfo/.buildinfo in an LLEXT ELF."""
    pos = max(0, elf_start_hint)
    while pos + 52 <= len(blob):
        idx = blob.find(b"\x7fELF", pos)
        if idx < 0:
            break
        if idx % 4 != 0:
            pos = idx + 1
            continue
        ei_class, shoff, shentsz, shnum, shstrndx = _read_elf_section_headers(blob, idx)
        if (
            ei_class
            and shoff > 0
            and 0 < shnum < 4096
            and shstrndx < shnum
            and idx + shoff + shnum * shentsz <= len(blob)
        ):
            if ei_class == 1:
                str_off, str_sz = struct.unpack_from(
                    "<16xII", blob, idx + shoff + shstrndx * shentsz
                )
            else:
                str_off, str_sz = struct.unpack_from(
                    "<24xQQ", blob, idx + shoff + shstrndx * shentsz
                )
            if idx + str_off + str_sz <= len(blob) and str_sz <= 1024 * 1024:
                shstr = blob[idx + str_off : idx + str_off + str_sz]
                for i in range(shnum):
                    ent_off = idx + shoff + i * shentsz
                    if ei_class == 1:
                        sh_name, _, _, _, s_off, s_sz = struct.unpack_from(
                            "<IIIIII", blob, ent_off
                        )
                    else:
                        sh_name, _, _, _, s_off, s_sz = struct.unpack_from(
                            "<IIQQQQ", blob, ent_off
                        )
                    if sh_name >= len(shstr):
                        continue
                    end = shstr.find(b"\x00", sh_name)
                    sec_name = shstr[sh_name : end if end >= 0 else None].decode(
                        "ascii", errors="replace"
                    )
                    if sec_name in (".mod_buildinfo", ".buildinfo") and s_sz >= 8:
                        if idx + s_off + 8 <= len(blob):
                            fmt, ver = struct.unpack_from("<II", blob, idx + s_off)
                            if fmt == SOF_MODULE_API_BUILD_INFO_FORMAT:
                                return ver, decode_mod_api_version(ver)
        pos = idx + 4
    return None


def _parse_module_struct(raw116: bytes, idx: int) -> Dict[str, Any]:
    """Parse 116-byte struct sof_man_module (either $AME manifest or runtime_info form)."""
    is_ame = raw116[:4] == b"$AME"
    mod_id_rt, state_flags = (
        (idx, 0) if is_ame else struct.unpack_from("<HH", raw116, 0)
    )
    name_raw = raw116[4:12]
    name = name_raw.split(b"\x00", 1)[0].decode("ascii", errors="replace").strip()
    uuid_str = format_sof_uuid(raw16=raw116[12:28])
    (type_bits,) = struct.unpack_from("<I", raw116, 28)
    tinfo = decode_mod_type(type_bits)
    (
        _entry_pt,
        cfg_offset,
        cfg_count,
        affinity_mask,
        inst_max,
        inst_bss_bytes,
    ) = struct.unpack_from("<IHHIHH", raw116, 64)
    return {
        "name": name,
        "uuid": uuid_str,
        "module_id": mod_id_rt,
        "state_flags": state_flags,
        "entry_index": idx,
        "type_bits": type_bits,
        "cfg_offset": cfg_offset,
        "cfg_count": cfg_count,
        "affinity_mask": affinity_mask,
        "instance_max_count": inst_max,
        "instance_bss_size": inst_bss_bytes,
        **tinfo,
    }


def parse_sof_manifest_image(
    blob: bytes,
    source_path: str = "",
    library_hint: str = "",
    uuid_symlink: bool = False,
) -> Dict[str, Any]:
    """Parse rimage $AM1 header + full $AME module table from an .ri or .llext binary."""
    fsz = len(blob)
    pos = 0
    while pos + SOF_MAN_FW_HEADER_LEN <= fsz:
        idx = blob.find(b"$AM1", pos)
        if idx < 0:
            break
        if idx % 4 != 0 or idx + SOF_MAN_FW_HEADER_LEN > fsz:
            pos = idx + 1
            continue
        (
            _hid,
            hdr_len,
            hdr_name_b,
            _preload,
            fw_flags,
            _feat_mask,
            maj,
            min_v,
            hot,
            bld,
            num_entries,
            _fw_compat,
            _hw_buf_len,
            _load_off,
        ) = struct.unpack_from("<4sI8sIII4H4I", blob, idx)
        step_off = idx + max(SOF_MAN_FW_HEADER_LEN, hdr_len)
        if (
            hdr_len < SOF_MAN_FW_HEADER_LEN
            or hdr_len > 4096
            or num_entries == 0
            or num_entries > 512
            or step_off + num_entries * SOF_MAN_MODULE_SIZE > fsz
        ):
            pos = idx + 4
            continue
        if blob[step_off : step_off + 4] != b"$AME":
            pos = idx + 4
            continue

        fw_ver = f"{maj}.{min_v}.{hot}.{bld}"
        hdr_name = hdr_name_b.split(b"\x00", 1)[0].decode("ascii", errors="replace").strip()
        src_lower = source_path.lower()
        is_llext = bool((fw_flags & 0x4) or src_lower.endswith((".llext", ".bin")))
        src_kind = "llext" if is_llext else "ri"
        table_end = step_off + num_entries * SOF_MAN_MODULE_SIZE
        build_info = parse_llext_mod_buildinfo(blob, elf_start_hint=table_end) if is_llext else None
        api_ver_str = build_info[1] if build_info else ""
        fname = os.path.basename(source_path) if source_path else library_hint
        lib_label = library_hint or fname or hdr_name

        modules: List[Dict[str, Any]] = []
        for m_idx in range(num_entries):
            m_off = step_off + m_idx * SOF_MAN_MODULE_SIZE
            mod = _parse_module_struct(blob[m_off : m_off + SOF_MAN_MODULE_SIZE], m_idx)
            mod.update(
                {
                    "fw_version": fw_ver,
                    "fw_image_flags": fw_flags,
                    "mod_api_version": api_ver_str,
                    "source_kind": src_kind,
                    "source": "llext" if is_llext else "builtin",
                    "file_name": fname,
                    "library_name": lib_label,
                    "fs_path": source_path,
                    "uuid_symlink": bool(uuid_symlink) if is_llext else False,
                }
            )
            modules.append(mod)

        return {
            "found": True,
            "header_name": hdr_name,
            "fw_version": fw_ver,
            "fw_image_flags": fw_flags,
            "is_library": is_llext,
            "source_kind": src_kind,
            "mod_api_version": api_ver_str,
            "num_modules": len(modules),
            "modules": modules,
        }
    return {
        "found": False,
        "header_name": "",
        "fw_version": "",
        "fw_image_flags": 0,
        "is_library": False,
        "source_kind": "",
        "mod_api_version": "",
        "num_modules": 0,
        "modules": [],
    }


def extract_fw_modules_tlv(fw_blob: bytes, max_tlv_bytes: int = 4096) -> bytes:
    """Pack a basefw firmware image's $AME table into a bounded modules_info TLV buffer."""
    if not fw_blob:
        return b""
    max_entries = max(1, (max_tlv_bytes - 4) // SOF_MAN_MODULE_SIZE)
    entries = bytearray()
    mod_cnt = 0

    # Prefer structured $AM1 header bounds when present
    parsed = parse_sof_manifest_image(fw_blob)
    if parsed.get("found"):
        idx = fw_blob.find(b"$AM1")
        while idx >= 0 and idx + SOF_MAN_FW_HEADER_LEN <= len(fw_blob):
            if idx % 4 == 0:
                hdr_len, num_entries = struct.unpack_from("<4xI28xI", fw_blob, idx)
                step_off = idx + max(SOF_MAN_FW_HEADER_LEN, hdr_len)
                if (
                    hdr_len >= SOF_MAN_FW_HEADER_LEN
                    and 0 < num_entries <= 512
                    and step_off + num_entries * SOF_MAN_MODULE_SIZE <= len(fw_blob)
                    and fw_blob[step_off : step_off + 4] == b"$AME"
                ):
                    for m_idx in range(min(num_entries, max_entries)):
                        m_off = step_off + m_idx * SOF_MAN_MODULE_SIZE
                        entry = bytearray(fw_blob[m_off : m_off + SOF_MAN_MODULE_SIZE])
                        struct.pack_into("<HH", entry, 0, m_idx, 2)
                        entries.extend(entry)
                        mod_cnt += 1
                    break
            idx = fw_blob.find(b"$AM1", idx + 4)

    # Fallback for raw synthetic blobs carrying bare $AME records without $AM1
    if mod_cnt == 0:
        pos = 0
        fsz = len(fw_blob)
        while mod_cnt < max_entries:
            idx = fw_blob.find(b"$AME", pos)
            if idx < 0 or idx + SOF_MAN_MODULE_SIZE > fsz:
                break
            if idx % 4 == 0 and 65 <= fw_blob[idx + 4] <= 90:
                entry = bytearray(fw_blob[idx : idx + SOF_MAN_MODULE_SIZE])
                struct.pack_into("<HH", entry, 0, mod_cnt, 2)
                entries.extend(entry)
                mod_cnt += 1
                pos = idx + SOF_MAN_MODULE_SIZE
            else:
                pos = idx + 4

    if mod_cnt == 0:
        return b""
    return struct.pack("<I", mod_cnt) + bytes(entries[: max_tlv_bytes - 4])


def parse_ipc4_libraries_info(data: bytes) -> List[Dict[str, Any]]:
    """Decode IPC4_LIBRARIES_INFO_GET (param 16) response payload."""
    if len(data) < 4:
        return []
    (lib_count,) = struct.unpack_from("<I", data, 0)
    libs: List[Dict[str, Any]] = []
    off = 4
    rec_sz = 24
    for _ in range(min(lib_count, 64)):
        if off + rec_sz > len(data):
            break
        lib_id, name_b, maj, min_v, hot, bld, num_mods = struct.unpack_from(
            "<I8sHHHHI", data, off
        )
        libs.append(
            {
                "lib_id": lib_id,
                "name": name_b.split(b"\x00", 1)[0].decode("ascii", errors="replace").strip(),
                "version": f"{maj}.{min_v}.{hot}.{bld}",
                "num_module_entries": num_mods,
            }
        )
        off += rec_sz
    return libs


def parse_ipc4_modules_info(
    data: bytes, libraries: Optional[List[Dict[str, Any]]] = None
) -> List[Dict[str, Any]]:
    """Decode IPC4_MODULES_INFO_GET (param 9) response payload with library metadata."""
    if len(data) < 4:
        return []
    lib_by_id = {int(lib["lib_id"]): lib for lib in (libraries or []) if "lib_id" in lib}
    (mod_count,) = struct.unpack_from("<I", data, 0)
    max_fit = (len(data) - 4) // SOF_MAN_MODULE_SIZE
    out: List[Dict[str, Any]] = []
    off = 4
    for idx in range(min(mod_count, max_fit, 512)):
        mod = _parse_module_struct(data[off : off + SOF_MAN_MODULE_SIZE], idx)
        mod_id = int(mod["module_id"])
        lib_id = (mod_id >> 12) & 0xF
        mod_index = mod_id & 0xFFF
        lib_meta = lib_by_id.get(lib_id)
        mod["lib_id"] = lib_id
        mod["mod_index"] = mod_index
        mod["library_name"] = (
            lib_meta.get("name", f"lib_{lib_id}")
            if lib_meta
            else ("basefw" if lib_id == 0 else f"lib_{lib_id}")
        )
        mod["fw_version"] = lib_meta.get("version", "") if lib_meta else ""
        mod["source"] = "llext" if (lib_id > 0 or mod.get("load_type", 0) == 1) else "builtin"
        out.append(mod)
        off += SOF_MAN_MODULE_SIZE
    return out


def match_fw_version_filter(actual: str, requested: str) -> bool:
    """Return True if actual FW version matches requested exact or prefix version."""
    req = (requested or "").strip().lstrip("vV")
    if not req or req.lower() == "all":
        return True
    act = (actual or "").strip().lstrip("vV")
    if not act:
        return False
    return act == req or act.startswith(req + ".")


def is_uuid_bin_filename(filename: str) -> bool:
    """Return True when filename matches SOF driver's <UUID>.bin LLEXT symlink scheme."""
    return bool(_UUID_BIN_RE.match(os.path.basename(filename)))


def _version_sort_key(ver: str) -> Tuple[int, ...]:
    parts: List[int] = []
    for p in ver.split("."):
        try:
            parts.append(int(p))
        except ValueError:
            parts.append(0)
    return tuple(parts)


def scan_fs_modules(
    fw_path: str = "",
    fw_name: str = "",
    lib_path: str = "",
    extra_dirs: Sequence[str] = (),
    sof_version: str = "",
    include_all_versions: bool = False,
) -> Dict[str, Any]:
    """Scan local firmware/LLEXT files and parse their embedded $AM1/$AME + ELF buildinfo."""
    seen_real_dirs: Set[str] = set()
    file_aliases: Dict[str, Dict[str, Any]] = {}
    scanned_roots: List[str] = []

    def _record_file(path: str, explicit_kind: str = "") -> None:
        if not os.path.isfile(path):
            return
        bname = os.path.basename(path)
        is_uuid_link = is_uuid_bin_filename(bname)
        if not (
            bname.endswith(".ri")
            or bname.endswith(".llext")
            or is_uuid_link
            or explicit_kind
        ):
            return
        real = os.path.realpath(path)
        info = file_aliases.get(real)
        if info is None:
            info = {
                "real_path": real,
                "display_path": path if not is_uuid_link else real,
                "uuid_symlink": is_uuid_link,
            }
            file_aliases[real] = info
        else:
            if is_uuid_link:
                info["uuid_symlink"] = True
            if not is_uuid_link and info["display_path"] == info["real_path"]:
                info["display_path"] = path

    def _walk_dir(root: str, max_depth: int = 4) -> None:
        if not root or not os.path.isdir(root):
            return
        scanned_roots.append(root)
        base_real = os.path.realpath(root)
        if base_real in seen_real_dirs:
            return
        seen_real_dirs.add(base_real)
        queue: collections.deque = collections.deque([(root, 0)])
        while queue:
            cur_dir, depth = queue.popleft()
            try:
                with os.scandir(cur_dir) as it:
                    entries = sorted(it, key=lambda e: e.name)
            except OSError:
                continue
            for entry in entries:
                ep = entry.path
                try:
                    if entry.is_dir(follow_symlinks=True):
                        if depth < max_depth:
                            r_sub = os.path.realpath(ep)
                            if r_sub not in seen_real_dirs:
                                seen_real_dirs.add(r_sub)
                                queue.append((ep, depth + 1))
                    elif entry.is_file(follow_symlinks=True):
                        _record_file(ep)
                except OSError:
                    continue

    explicit_dirs = [d for d in extra_dirs if d]
    if explicit_dirs:
        for item in explicit_dirs:
            if os.path.isfile(item):
                _record_file(item, explicit_kind="auto")
            elif os.path.isdir(item):
                _walk_dir(item, max_depth=5)
    else:
        for base_root in ("/lib/firmware", "/vendor/firmware"):
            if fw_path and fw_name:
                _record_file(os.path.join(base_root, fw_path, fw_name))
                _record_file(os.path.join(base_root, fw_path, "community", fw_name))
            if fw_path:
                _walk_dir(os.path.join(base_root, fw_path), max_depth=3)
            if lib_path:
                _walk_dir(os.path.join(base_root, lib_path), max_depth=3)

        if include_all_versions or (not fw_path and not lib_path):
            for base_root in ("/lib/firmware/intel", "/vendor/firmware/intel"):
                if not os.path.isdir(base_root):
                    continue
                try:
                    subs = sorted(os.listdir(base_root))
                except OSError:
                    subs = []
                for sub in subs:
                    if sub.startswith(("sof-ipc4", "sof")):
                        cand = os.path.join(base_root, sub)
                        if os.path.isdir(cand):
                            _walk_dir(cand, max_depth=4)

    all_modules: List[Dict[str, Any]] = []
    versions_found: Set[str] = set()
    files_parsed = 0
    for real_p in sorted(file_aliases):
        meta = file_aliases[real_p]
        disp_p = meta["display_path"]
        try:
            st_sz = os.path.getsize(real_p)
            if st_sz <= 0 or st_sz > 32 * 1024 * 1024:
                continue
            with open(real_p, "rb") as f:
                blob = f.read()
        except OSError:
            continue
        parsed = parse_sof_manifest_image(
            blob,
            source_path=disp_p,
            uuid_symlink=bool(meta["uuid_symlink"]),
        )
        if not parsed.get("found"):
            continue
        files_parsed += 1
        fv = parsed.get("fw_version", "")
        if fv:
            versions_found.add(fv)
        all_modules.extend(parsed["modules"])

    filtered_modules = [
        m
        for m in all_modules
        if match_fw_version_filter(str(m.get("fw_version", "")), sof_version)
    ]
    return {
        "active_fw_path": fw_path,
        "active_fw_name": fw_name,
        "active_lib_path": lib_path,
        "requested_version": sof_version,
        "available_versions": sorted(versions_found, key=_version_sort_key),
        "scanned_roots": list(dict.fromkeys(scanned_roots)),
        "files_count": files_parsed,
        "modules": filtered_modules,
    }


def reconcile_module_inventory(
    fs_inv: Dict[str, Any],
    dsp_inv: Dict[str, Any],
    running_fw_version: str = "",
) -> Dict[str, Any]:
    """Merge FS module manifests and live DSP-resident module queries by UUID/name."""
    fs_mods = list(fs_inv.get("modules") or [])
    dsp_mods = list(dsp_inv.get("modules") or [])
    dsp_libs = list(dsp_inv.get("libraries") or [])

    merged: List[Dict[str, Any]] = []
    by_uuid_ver: Dict[Tuple[str, str], int] = {}
    by_uuid: Dict[str, int] = {}
    by_name: Dict[str, int] = {}

    for fm in fs_mods:
        row = {
            "name": fm.get("name", ""),
            "uuid": str(fm.get("uuid", "")).upper(),
            "source": fm.get("source", "llext" if fm.get("source_kind") == "llext" else "builtin"),
            "location": "FS-only",
            "on_fs": True,
            "in_dsp": False,
            "module_id": None,
            "lib_id": None,
            "state_flags": None,
            "library_name": fm.get("library_name") or fm.get("file_name", ""),
            "fw_version": fm.get("fw_version", ""),
            "mod_api_version": fm.get("mod_api_version", ""),
            "uuid_symlink": bool(fm.get("uuid_symlink", False)),
            "domain": fm.get("domain", ""),
            "user_mode": bool(fm.get("user_mode", False)),
            "load_type": fm.get("load_type", 0),
            "instance_max_count": fm.get("instance_max_count", 0),
            "instance_bss_size": fm.get("instance_bss_size", 0),
            "fs_path": fm.get("fs_path", ""),
        }
        idx = len(merged)
        merged.append(row)
        u = row["uuid"]
        fv = row["fw_version"]
        if u and u != "00000000-0000-0000-0000-000000000000":
            if fv and (u, fv) not in by_uuid_ver:
                by_uuid_ver[(u, fv)] = idx
            if u not in by_uuid:
                by_uuid[u] = idx
        nm = row["name"].upper()
        if nm and nm not in by_name:
            by_name[nm] = idx

    for dm in dsp_mods:
        u = str(dm.get("uuid", "")).upper()
        fv = str(dm.get("fw_version", ""))
        nm = str(dm.get("name", "")).upper()
        match_idx = None
        if u and u != "00000000-0000-0000-0000-000000000000":
            if fv:
                match_idx = by_uuid_ver.get((u, fv))
            if match_idx is None:
                match_idx = by_uuid.get(u)
        if match_idx is None and (not u or u == "00000000-0000-0000-0000-000000000000") and nm:
            match_idx = by_name.get(nm)

        if match_idx is not None:
            row = merged[match_idx]
            row["in_dsp"] = True
            row["location"] = "FS+DSP"
            row["module_id"] = dm.get("module_id")
            row["lib_id"] = dm.get("lib_id")
            row["state_flags"] = dm.get("state_flags")
            if dm.get("fw_version") and not row.get("fw_version"):
                row["fw_version"] = dm["fw_version"]
            if dm.get("library_name") and not row.get("library_name"):
                row["library_name"] = dm["library_name"]
        else:
            merged.append(
                {
                    "name": dm.get("name", ""),
                    "uuid": u,
                    "source": dm.get("source", "builtin"),
                    "location": "DSP-only",
                    "on_fs": False,
                    "in_dsp": True,
                    "module_id": dm.get("module_id"),
                    "lib_id": dm.get("lib_id"),
                    "state_flags": dm.get("state_flags"),
                    "library_name": dm.get("library_name", ""),
                    "fw_version": dm.get("fw_version", ""),
                    "mod_api_version": "",
                    "uuid_symlink": False,
                    "domain": dm.get("domain", ""),
                    "user_mode": bool(dm.get("user_mode", False)),
                    "load_type": dm.get("load_type", 0),
                    "instance_max_count": dm.get("instance_max_count", 0),
                    "instance_bss_size": dm.get("instance_bss_size", 0),
                    "fs_path": "",
                }
            )

    merged.sort(
        key=lambda r: (
            0 if r["in_dsp"] else 1,
            0 if r["source"] == "builtin" else 1,
            int(r["module_id"]) if r["module_id"] is not None else 0xFFFFF,
            r["fw_version"],
            r["name"],
        )
    )

    summary = {
        "total": len(merged),
        "fs_total": sum(1 for r in merged if r["on_fs"]),
        "fs_builtin": sum(1 for r in merged if r["on_fs"] and r["source"] == "builtin"),
        "fs_llext": sum(1 for r in merged if r["on_fs"] and r["source"] == "llext"),
        "dsp_total": sum(1 for r in merged if r["in_dsp"]),
        "dsp_libraries": len(dsp_libs),
        "resident_matched": sum(1 for r in merged if r["on_fs"] and r["in_dsp"]),
        "fs_only": sum(1 for r in merged if r["location"] == "FS-only"),
        "dsp_only": sum(1 for r in merged if r["location"] == "DSP-only"),
    }
    return {
        "summary": summary,
        "dsp_available": bool(dsp_inv.get("dsp_available", False)),
        "dsp_status": dsp_inv.get("dsp_status", ""),
        "fs_supported": bool(fs_inv.get("supported", True)),
        "active_fw_path": fs_inv.get("active_fw_path", ""),
        "active_fw_name": fs_inv.get("active_fw_name", ""),
        "active_lib_path": fs_inv.get("active_lib_path", ""),
        "running_fw_version": running_fw_version or fs_inv.get("active_fw_version", ""),
        "requested_version": fs_inv.get("requested_version", ""),
        "available_versions": sorted(
            fs_inv.get("available_versions", []), key=_version_sort_key
        ),
        "scanned_roots": fs_inv.get("scanned_roots", []),
        "files_count": fs_inv.get("files_count", 0),
        "libraries": dsp_libs,
        "modules": merged,
    }


def _extract_dsp_fw_version(dsp_inv: Dict[str, Any]) -> str:
    for lib in dsp_inv.get("libraries") or []:
        if int(lib.get("lib_id", -1)) == 0:
            v = str(lib.get("version", "")).strip()
            if v and v != "0.0.0.0":
                return v
    return ""


def gather_module_inventory(
    backend_obj: Any,
    scope: str = "all",
    sof_version: str = "",
    extra_dirs: Sequence[str] = (),
    wake_dsp: bool = False,
    include_all_versions: bool = False,
) -> Dict[str, Any]:
    """Shared module inventory orchestrator defaulting to running FW version & target device."""
    want_fs = scope in ("all", "fs")
    want_dsp = scope in ("all", "dsp")

    dsp_inv = (
        backend_obj.query_dsp_modules(wake_dsp=wake_dsp)
        if want_dsp
        else {
            "dsp_available": False,
            "dsp_status": "skipped (--modules fs)",
            "libraries": [],
            "modules": [],
        }
    )

    running_ver = _extract_dsp_fw_version(dsp_inv)
    if not running_ver and hasattr(backend_obj, "query_running_fw_version"):
        try:
            running_ver = str(backend_obj.query_running_fw_version() or "").strip()
            if running_ver == "0.0.0.0":
                running_ver = ""
        except Exception:
            running_ver = ""

    explicit_ver = (sof_version or "").strip()
    if explicit_ver.lower() == "all":
        effective_ver = "all"
    elif explicit_ver:
        effective_ver = explicit_ver
    elif include_all_versions or extra_dirs:
        effective_ver = ""
    else:
        effective_ver = running_ver

    fs_inv = (
        backend_obj.query_fs_modules(
            sof_version=effective_ver,
            extra_dirs=extra_dirs,
            include_all_versions=include_all_versions,
        )
        if want_fs
        else {"supported": True, "modules": []}
    )

    if not running_ver:
        act_v = str(fs_inv.get("active_fw_version") or "").strip()
        if act_v and act_v != "0.0.0.0":
            running_ver = act_v
            if want_fs and not effective_ver and not include_all_versions and not extra_dirs:
                fs_inv["modules"] = [
                    m
                    for m in fs_inv.get("modules", [])
                    if match_fw_version_filter(str(m.get("fw_version", "")), running_ver)
                ]
                fs_inv["requested_version"] = running_ver

    if dsp_inv.get("modules") and running_ver:
        for dm in dsp_inv["modules"]:
            if not dm.get("fw_version"):
                dm["fw_version"] = running_ver

    return reconcile_module_inventory(fs_inv, dsp_inv, running_fw_version=running_ver)


# -----------------------------------------------------------------------------
# Binary Parsers for Firmware Windows & IPC4 BaseFW TLVs
# -----------------------------------------------------------------------------
WELL_KNOWN_IPC4_MODULES = {
    0x0000: "basefw",
    0x0001: "mixin",
    0x0002: "mixout",
    0x0003: "copier",
    0x0004: "peakvol",
    0x0005: "src",
    0x0006: "asrc",
    0x0007: "probe",
    0x0008: "updown_mix",
    0x0009: "smart_amp",
    0x000A: "dts",
    0x000B: "dolby",
    0x000C: "eq_iir",
    0x000D: "eq_fir",
    0x000E: "drc",
    0x000F: "tdfb",
    0x0010: "crossover",
    0x0011: "multiband_drc",
    0x0012: "aria",
    0x0013: "igo_nr",
    0x0094: "copier",
    0x0095: "mixin",
    0x0096: "mixout",
    0x0097: "gain",
    0x0098: "src",
    0x0099: "wov_detect",
}


def sof_tel2_slot_bias(buf: bytes) -> int:
    if len(buf) >= SOF_TEL_EXT_HDR_OFFSET + 64:
        (magic,) = struct.unpack_from("<I", buf, SOF_TEL_EXT_HDR_OFFSET)
        if magic == SOF_TEL_EXT_MAGIC:
            return 0
    if len(buf) >= SOF_TEL_EXT_DEBUGFS_HDR_OFFSET + 64:
        (magic,) = struct.unpack_from("<I", buf, SOF_TEL_EXT_DEBUGFS_HDR_OFFSET)
        if magic == SOF_TEL_EXT_MAGIC:
            return 4
    return -1


class TelemetryParser:
    def __init__(self):
        self.prev_ts: float = 0.0
        self.prev_ticks: Dict[int, int] = {}
        self.prev_ccount: Dict[int, int] = {}
        self.module_name_lookup: Dict[int, str] = dict(WELL_KNOWN_IPC4_MODULES)
        self.cached_modules: Dict[int, str] = {}
        self.cached_hpsram: Optional[SramSegmentState] = None
        self.cached_lpsram: Optional[SramSegmentState] = None
        self.cached_core_kcps: Dict[int, int] = {}
        self.cached_enabled_cores_mask: int = 0
        self.cached_ext_perf: List[ComponentPerfItem] = []

    def lookup_module_name(self, mod_id: int) -> str:
        return (
            self.cached_modules.get(mod_id)
            or self.module_name_lookup.get(mod_id, f"mod_0x{mod_id:02x}")
        )

    def parse_cdev_info_into(self, raw_info: bytes, snap: TelemetrySnapshot):
        if len(raw_info) < 140:
            return
        (
            abi_ver,
            ipc_type,
            fw_state,
            dsp_power_state,
            pm_active,
            num_cores,
            enabled_cores_mask,
            max_payload,
            ver_maj,
            ver_min,
            ver_mic,
            ver_bld,
            hw_ip,
            plat_bytes,
            fw_bytes,
        ) = struct.unpack_from("<IIIIIIIIHHHHI32s64s", raw_info, 0)

        snap.ipc_type = ipc_type
        snap.fw_state = fw_state
        snap.fw_state_name = FW_STATE_NAMES.get(fw_state, f"STATE_{fw_state}")
        snap.dsp_power_state = dsp_power_state
        snap.pm_runtime_active = bool(pm_active)
        snap.num_cores = max(1, min(8, num_cores))
        snap.enabled_cores_mask = enabled_cores_mask
        snap.fw_version = f"{ver_maj}.{ver_min}.{ver_mic}.{ver_bld}"
        plat_raw = plat_bytes.split(b"\x00", 1)[0].decode("ascii", errors="replace")
        snap.platform, did = dsp_clocks.split_platform_did(plat_raw)
        snap.pci_did = f"{did[0]:04x}:{did[1]:04x}" if did else ""
        clk = dsp_clocks.lookup_dsp_clock_hz(did, snap.platform)
        snap.dsp_clock_hz = clk.hz
        snap.dsp_clock_source = clk.source
        snap.fw_filename = fw_bytes.split(b"\x00", 1)[0].decode("ascii", errors="replace")

        off = 140
        snap.windows = []
        for _ in range(4):
            if off + 16 <= len(raw_info):
                wid, boff, wsz, wfl = struct.unpack_from("<IIII", raw_info, off)
                snap.windows.append(WindowInfo(wid, boff, wsz, bool(wfl)))
                off += 16

        snap.debug_slots = []
        for _ in range(16):
            if off + 32 <= len(raw_info):
                sidx, resid, stype, vma, woff, boff, ssz, _ = struct.unpack_from(
                    "<IIIIIIII", raw_info, off
                )
                snap.debug_slots.append(
                    DebugSlotInfo(
                        sidx, resid, stype, slot_type_name(stype), vma, woff, boff, ssz
                    )
                )
                off += 32

    def parse_modules_info_tlv(self, data: bytes):
        if len(data) < 4:
            return
        (mod_count,) = struct.unpack_from("<I", data, 0)
        mod_count = min(mod_count, 256)
        off = 4
        for idx in range(mod_count):
            if off + 116 > len(data):
                break
            mod_id_rt, _ = struct.unpack_from("<HH", data, off)
            if data[off : off + 4] == b"$AME":
                mod_id_rt = idx
            name_raw = data[off + 4 : off + 12]
            mname = name_raw.split(b"\x00", 1)[0].decode("ascii", errors="replace").strip()
            if mname:
                self.cached_modules[mod_id_rt] = mname
                self.cached_modules[idx] = mname
                self.module_name_lookup[mod_id_rt] = mname
                self.module_name_lookup[idx] = mname
            off += 116

    def parse_memory_state_tlv(self, data: bytes) -> Tuple[bool, bool]:
        got_hp = False
        got_lp = False
        off = 0
        while off + 8 <= len(data):
            ttype, tlen = struct.unpack_from("<II", data, off)
            off += 8
            if tlen == 0 or off + tlen > len(data):
                break
            val = data[off : off + tlen]
            off += tlen

            if len(val) < 12:
                continue
            free_pages, ebb_dwords = struct.unpack_from("<II", val, 0)
            if ebb_dwords > 8 or 8 + ebb_dwords * 4 + 4 > len(val):
                continue
            pgctl_masks = struct.unpack_from(f"<{ebb_dwords}I", val, 8) if ebb_dwords > 0 else ()
            (bank_count,) = struct.unpack_from("<I", val, 8 + ebb_dwords * 4)
            if ebb_dwords > 0:
                bank_count = min(bank_count, ebb_dwords * 32, 64)
            else:
                bank_count = 0

            seg = SramSegmentState("HPSRAM" if ttype == 1 else "LPSRAM")
            seg.total_banks = bank_count
            seg.total_phys_pages = bank_count * (32 if ttype == 1 else 16)
            seg.free_phys_pages = free_pages
            for b in range(bank_count):
                dword_idx = b // 32
                bit_idx = b % 32
                is_gated = bool((pgctl_masks[dword_idx] >> bit_idx) & 1)
                is_powered = not is_gated
                seg.bank_powered.append(is_powered)
                if is_powered:
                    seg.powered_banks += 1
                else:
                    seg.gated_banks += 1

            alloc_off = 12 + ebb_dwords * 4
            for _ in range(bank_count):
                if alloc_off + 2 <= len(val):
                    (amask,) = struct.unpack_from("<H", val, alloc_off)
                    seg.bank_alloc_mask.append(amask)
                    alloc_off += 2

            if ttype == 1 and seg.total_banks > 0:
                self.cached_hpsram = seg
                got_hp = True
            elif ttype == 0 and seg.total_banks > 0:
                self.cached_lpsram = seg
                got_lp = True
        return got_hp, got_lp

    def parse_power_state_tlv(self, data: bytes, snap: TelemetrySnapshot):
        off = 0
        while off + 8 <= len(data):
            ttype, tlen = struct.unpack_from("<II", data, off)
            off += 8
            if off + tlen > len(data):
                break
            val = data[off : off + tlen]
            off += tlen
            if ttype == 0 and tlen >= 4:
                (mask,) = struct.unpack_from("<I", val, 0)
                snap.enabled_cores_mask = mask
                if mask > 0:
                    self.cached_enabled_cores_mask = mask
            elif ttype == 1 and tlen >= 4:
                n = tlen // 4
                kcps_arr = struct.unpack_from(f"<{n}I", val, 0)
                for cid, kv in enumerate(kcps_arr):
                    self.cached_core_kcps[cid] = 0 if (kv >= 0xFFFFFF00 or kv > 2_000_000) else kv

    @staticmethod
    def _extract_kcps_records(
        perf_win3: bytes, pmw2_win3: bytes
    ) -> Dict[int, Tuple[int, int]]:
        kcps_map: Dict[int, Tuple[int, int]] = {}
        if len(pmw2_win3) >= SOF_TEL_MW3_HDR_OFFSET + 4:
            (mw3_magic,) = struct.unpack_from("<I", pmw2_win3, SOF_TEL_MW3_HDR_OFFSET)
            if mw3_magic == SOF_TEL_MW3_MAGIC:
                for i in range(SOF_TEL_MW3_MAX_COMP_ITEMS):
                    poff = i * SOF_TEL_MW3_COMP_PERF_STRIDE
                    if poff + 16 > len(pmw2_win3):
                        break
                    rid, _flg, pk, av = struct.unpack_from("<IIII", pmw2_win3, poff)
                    if rid not in (0, 0xFFFFFFFF):
                        kcps_map[rid] = (pk, av)
        for off in range(0, len(perf_win3) - 31, 32):
            rid, _flg, pk, av = struct.unpack_from("<IIII", perf_win3, off)
            if rid in (0, 0xFFFFFFFF):
                break
            if rid not in kcps_map:
                kcps_map[rid] = (pk, av)
        return kcps_map

    @staticmethod
    def _extract_default_period_us(tel2: bytes) -> int:
        bias = sof_tel2_slot_bias(tel2)
        if bias >= 0:
            ppl_off = SOF_TEL_OFF_PPL_SEC - bias
            if ppl_off + 400 <= len(tel2):
                act_ppls, _ = struct.unpack_from("<HH", tel2, ppl_off)
                for p_i in range(min(16, act_ppls if act_ppls > 0 else 16)):
                    poff = ppl_off + 80 + p_i * 20
                    _pid, _pcore, _pprio, _pst, _pcomp, _pattr, pper = struct.unpack_from(
                        "<HBBBBHI", tel2, poff
                    )
                    if pper > 0:
                        return pper
        return 1000

    def parse_ext_perf_tlv(
        self,
        data: bytes,
        kcps_by_res: Optional[Dict[int, Tuple[int, int]]] = None,
        period_us: int = 1000,
    ):
        if len(data) < 4:
            return
        (count,) = struct.unpack_from("<I", data, 0)
        if count == 0:
            self.cached_ext_perf = []
            return
        if count > 256:
            return
        items: List[ComponentPerfItem] = []
        off = 4
        rem = len(data) - 4
        if rem >= count * 48:
            stride = 48
        elif rem >= count * 32:
            stride = 32
        else:
            stride = 16

        eff_period_us = period_us if period_us > 0 else 1000
        for _ in range(count):
            if off + stride > len(data):
                break
            if stride == 48:
                (
                    res_id,
                    flags,
                    peak_cyc,
                    total_cyc,
                    iters,
                    _r_peak,
                    _r_tot,
                    _r_it,
                ) = struct.unpack_from("<IIIQQIQQ", data, off)
                rec_kcps = kcps_by_res.get(res_id) if kcps_by_res else None
                if rec_kcps is not None and (rec_kcps[0] > 0 or rec_kcps[1] > 0):
                    peak_kcps, avg_kcps = rec_kcps
                else:
                    peak_kcps = (
                        int((peak_cyc * 1000) // eff_period_us)
                        if peak_cyc >= 1000
                        else int(peak_cyc)
                    )
                    avg_kcps = (
                        int((total_cyc * 1000) // (iters * eff_period_us))
                        if iters > 0
                        else peak_kcps
                    )
                cycles = total_cyc
            elif stride == 32:
                res_id, flags, peak_kcps, avg_kcps, iters, cycles = struct.unpack_from(
                    "<IIIIQQ", data, off
                )
            else:
                res_id, flags, peak_kcps, avg_kcps = struct.unpack_from(
                    "<IIII", data, off
                )
                iters, cycles = 0, 0
            off += stride
            if res_id == 0 and peak_kcps == 0 and avg_kcps == 0 and cycles == 0:
                continue
            if res_id == 0xFFFFFFFF:
                continue
            mod_id = res_id & 0xFFFF
            inst_id = (res_id >> 16) & 0xFFFF
            mname = (
                f"Core {inst_id} Summary"
                if mod_id == 0
                else self.lookup_module_name(mod_id)
            )
            pmode = "DP" if (flags & 1) else "LL"
            removed = bool((flags >> 31) & 1)
            items.append(
                ComponentPerfItem(
                    resource_id=res_id,
                    module_id=mod_id,
                    instance_id=inst_id,
                    module_name=mname,
                    core_id=inst_id if mod_id == 0 else 0,
                    power_mode=pmode,
                    is_removed=removed,
                    avg_kcps=avg_kcps,
                    peak_kcps=peak_kcps,
                    iterations=iters,
                    total_cycles=cycles,
                )
            )
        self.cached_ext_perf = items

    def parse_tel2_and_pmw2(
        self,
        tel2: bytes,
        pmw2: bytes,
        snap: TelemetrySnapshot,
        got_hp_tlv: bool = False,
        got_lp_tlv: bool = False,
    ):
        """Parse Extended Telemetry v2 (TEL2 4KB slot & PMW2 8KB window)."""
        bias = sof_tel2_slot_bias(tel2)
        if bias >= 0:
            snap.tel2_present = True
            hdr_off = SOF_TEL_EXT_HDR_OFFSET - bias
            if hdr_off + 16 <= len(tel2):
                _, ver, max_cores, num_secs, seq, ts_us = struct.unpack_from(
                    "<IBBHII", tel2, hdr_off
                )
                snap.tel2_seq = seq
                snap.tel2_timestamp_us = ts_us

            # 1. Hot Line 0 (0x0140)
            hl_off = SOF_TEL_OFF_HOT_LINE0 - bias
            ppl_xruns: List[int] = [0] * 16
            if hl_off + 64 <= len(tel2):
                vals = struct.unpack_from("<5H5H5HH16H", tel2, hl_off)
                ll_ov = vals[0:5]
                dp_miss = vals[5:10]
                act_ll = vals[10:15]
                snap.total_xrun_events = vals[15]
                ppl_xruns = list(vals[16:32])
                for c in range(min(5, len(snap.cores))):
                    snap.cores[c].ll_overruns = ll_ov[c]
                    snap.cores[c].dp_deadline_misses = dp_miss[c]
                    snap.cores[c].active_ll_tasks = act_ll[c]

            # 2. Gateway Hot (0x0180, 16 x 8B)
            gw_hot_off = SOF_TEL_OFF_GW_HOT - bias
            gw_hot_list = []
            if gw_hot_off + 128 <= len(tel2):
                for g in range(16):
                    tot_kb_f, avail_b, xrun_c = struct.unpack_from(
                        "<IHH", tel2, gw_hot_off + g * 8
                    )
                    gw_hot_list.append((tot_kb_f, avail_b, xrun_c))

            # 3. Memory Section (0x0240, 256B)
            mem_off = SOF_TEL_OFF_MEM_SEC - bias
            if mem_off + 256 <= len(tel2):
                (
                    hp_free,
                    hp_tot,
                    lp_free,
                    lp_tot,
                    ebb_lo,
                    ebb_hi,
                    lp_ebb,
                    _rsvd,
                ) = struct.unpack_from("<HHHHIIII", tel2, mem_off)

                if hp_tot > 0:
                    snap.hpsram.total_phys_pages = hp_tot
                    snap.hpsram.free_phys_pages = hp_free
                    if not got_hp_tlv or snap.hpsram.total_banks == 0:
                        hp_banks = (hp_tot + 31) // 32
                        pwr_hp = bin(ebb_lo).count("1") + bin(ebb_hi).count("1")
                        snap.hpsram.total_banks = hp_banks
                        snap.hpsram.powered_banks = (
                            min(hp_banks, pwr_hp)
                            if pwr_hp > 0
                            else (hp_banks if hp_free < hp_tot else 0)
                        )
                        snap.hpsram.gated_banks = max(
                            0, snap.hpsram.total_banks - snap.hpsram.powered_banks
                        )
                        snap.hpsram.bank_powered = [
                            bool(((ebb_lo if b < 32 else ebb_hi) >> (b % 32)) & 1)
                            if pwr_hp > 0
                            else (b < snap.hpsram.powered_banks)
                            for b in range(hp_banks)
                        ]
                    self.cached_hpsram = snap.hpsram
                if lp_tot > 0:
                    snap.lpsram.total_phys_pages = lp_tot
                    snap.lpsram.free_phys_pages = lp_free
                    if not got_lp_tlv or snap.lpsram.total_banks == 0:
                        lp_banks = (lp_tot + 15) // 16
                        pwr_lp = bin(lp_ebb).count("1")
                        snap.lpsram.total_banks = lp_banks
                        snap.lpsram.powered_banks = (
                            min(lp_banks, pwr_lp)
                            if pwr_lp > 0
                            else (lp_banks if lp_free < lp_tot else 0)
                        )
                        snap.lpsram.gated_banks = max(
                            0, snap.lpsram.total_banks - snap.lpsram.powered_banks
                        )
                        snap.lpsram.bank_powered = [
                            bool((lp_ebb >> b) & 1)
                            if pwr_lp > 0
                            else (b < snap.lpsram.powered_banks)
                            for b in range(lp_banks)
                        ]
                    self.cached_lpsram = snap.lpsram

                # Heaps[6] (each 20B at mem_off + 24)
                snap.heaps = []
                tot_alloc = 0
                tot_free = 0
                tot_max = 0
                tot_cap = 0
                for h_idx in range(6):
                    hoff = mem_off + 24 + h_idx * 20
                    htype, hfail, htot, halloc, hfree, hmax = struct.unpack_from(
                        "<HHIIII", tel2, hoff
                    )
                    if htype == 0 and htot == 0 and halloc == 0:
                        continue
                    is_dram = (htype == 4)  # SOF_TEL_HEAP_L3_IMR
                    hname = HEAP_TYPE_NAMES.get(htype, f"HEAP_{htype}")
                    snap.heaps.append(
                        HeapTelemetry(
                            heap_type=htype,
                            name=hname,
                            is_dram=is_dram,
                            total_bytes=htot,
                            allocated_bytes=halloc,
                            free_bytes=hfree,
                            max_allocated_bytes=hmax,
                            alloc_fail_count=hfail,
                        )
                    )
                    if is_dram:
                        snap.dram_used_kb += halloc / 1024.0
                        snap.dram_hwm_kb += hmax / 1024.0
                        snap.dram_total_kb += htot / 1024.0
                    else:
                        tot_alloc += halloc
                        tot_free += hfree
                        tot_max += hmax
                        tot_cap += htot

                snap.heap_allocated_bytes = tot_alloc
                snap.heap_free_bytes = tot_free
                snap.heap_max_bytes = tot_max
                snap.heap_total_bytes = tot_cap

                # VMH & fast_get (at mem_off + 144)
                vmh_off = mem_off + 144
                vmh_reg_sz, vmh_cnt, vmh_oom = struct.unpack_from("<IHH", tel2, vmh_off)
                snap.vmh_region_size = vmh_reg_sz
                snap.vmh_bundle_count = vmh_cnt
                snap.vmh_oom_total = vmh_oom
                snap.vmh_bundles = []
                for b_idx in range(10):
                    boff = vmh_off + 8 + b_idx * 8
                    bshift, _, btot, bused, bmax = struct.unpack_from("<BBHHH", tel2, boff)
                    if btot > 0 or bused > 0:
                        snap.vmh_bundles.append(
                            VmhBundleInfo(
                                blk_sz_shift=bshift,
                                block_size_bytes=(1 << bshift) if bshift < 31 else 0,
                                total_blocks=btot,
                                used_blocks=bused,
                                max_blocks_or_oom=bmax,
                            )
                        )
                fg_off = vmh_off + 88
                f_act, f_fail, f_tot, f_peak, f_calls = struct.unpack_from(
                    "<HHIII", tel2, fg_off
                )
                snap.fast_get = FastGetInfo(
                    active_entries=f_act,
                    fail_count=f_fail,
                    total_sram_bytes=f_tot,
                    peak_sram_bytes=f_peak,
                    total_get_calls=f_calls,
                )

            # 4. VRegion Section (0x0340, 512B)
            vr_off = SOF_TEL_OFF_VREG_SEC - bias
            if vr_off + 512 <= len(tel2):
                vt_p, vf_p, vmin_p, ve_in, vfail, vbase = struct.unpack_from(
                    "<HHHHII", tel2, vr_off
                )
                vsec = VregionSectionInfo(
                    total_pages=vt_p,
                    free_pages=vf_p,
                    min_free_pages=vmin_p,
                    num_elems_in_use=ve_in,
                    alloc_fail_count=vfail,
                    region_base_va=vbase,
                )
                for e_i in range(16):
                    epages, evpage = struct.unpack_from("<HH", tel2, vr_off + 16 + e_i * 4)
                    if epages > 0:
                        vsec.velems.append((epages, evpage))
                act_vr, tot_vr = struct.unpack_from("<HH", tel2, vr_off + 80)
                vsec.active_vregion_count = act_vr
                vsec.total_vregions_created = tot_vr
                for r_i in range(16):
                    roff = vr_off + 128 + r_i * 24
                    r_va, r_pg, r_uc, r_tf, r_lsz, r_lused, r_ialloc, r_ifree, r_lfc = (
                        struct.unpack_from("<IHBBIIIHH", tel2, roff)
                    )
                    if r_va != 0 or r_pg > 0:
                        vsec.vregions.append(
                            VregionInfo(
                                base_va=r_va,
                                total_pages=r_pg,
                                use_count=r_uc,
                                type_and_flags=r_tf,
                                lifetime_size_bytes=r_lsz,
                                lifetime_used_bytes=r_lused,
                                interim_alloc_bytes=r_ialloc,
                                interim_free_kb=r_ifree,
                                lifetime_free_count=r_lfc,
                            )
                        )
                snap.vregion_sec = vsec

            # 5. Pipelines Section (0x0540, 384B)
            ppl_off = SOF_TEL_OFF_PPL_SEC - bias
            if ppl_off + 384 <= len(tel2):
                for c_i in range(5):
                    coff = ppl_off + c_i * 12
                    cid, ll_c, dp_c, ap_c, kcps_b, _ = struct.unpack_from("<BBBBII", tel2, coff)
                    if c_i < len(snap.cores):
                        snap.cores[c_i].active_ll_tasks = max(snap.cores[c_i].active_ll_tasks, ll_c)
                        snap.cores[c_i].active_dp_tasks = dp_c
                        snap.cores[c_i].active_ppl_count = ap_c
                        if snap.cores[c_i].budget_kcps == 0 and kcps_b > 0:
                            snap.cores[c_i].budget_kcps = kcps_b
                act_ppls, tot_comps = struct.unpack_from("<HH", tel2, ppl_off + 60)
                snap.pipelines = []
                for p_i in range(16):
                    poff = ppl_off + 64 + p_i * 20
                    pid, pcore, pprio, pst, pcomp, pattr, pper, psched, pxrun_b = (
                        struct.unpack_from("<HBBBBHIIi", tel2, poff)
                    )
                    if pst != 0 or pcomp > 0:
                        snap.pipelines.append(
                            PipelineInfo(
                                pipeline_id=pid,
                                core=pcore,
                                priority=pprio,
                                status=pst,
                                status_name=PPL_STATUS_NAMES.get(pst, f"ST_{pst}"),
                                comp_count=pcomp,
                                attributes=pattr,
                                period_us=pper,
                                sched_comp_id=psched,
                                last_xrun_bytes=pxrun_b,
                                xrun_count=ppl_xruns[p_i] if p_i < len(ppl_xruns) else 0,
                            )
                        )

            # 6. DAI Gateways Section (0x06C0, 256B)
            dai_off = SOF_TEL_OFF_DAI_SEC - bias
            if dai_off + 256 <= len(tel2):
                snap.gateways = []
                for g_i in range(16):
                    goff = dai_off + g_i * 16
                    gtype, gidx, gdir, gdma, gcomp, gst, ggrp, gper, gbuf = (
                        struct.unpack_from("<BBBbIBBHI", tel2, goff)
                    )
                    tot_kbf, avail_b, xrun_c = (
                        gw_hot_list[g_i] if g_i < len(gw_hot_list) else (0, 0, 0)
                    )
                    if gtype != 0 or gst != 0 or tot_kbf > 0:
                        snap.gateways.append(
                            GatewayInfo(
                                slot_idx=g_i,
                                gw_type=gtype,
                                type_name=GW_TYPE_NAMES.get(gtype, f"GW_{gtype}"),
                                index=gidx,
                                direction=gdir,
                                dma_chan=gdma,
                                comp_id=gcomp,
                                state=gst,
                                group_id=ggrp,
                                period_bytes=gper,
                                dma_buf_size=gbuf,
                                total_kb_or_frames=tot_kbf,
                                dma_buf_avail_bytes=avail_b,
                                xrun_or_skip_count=xrun_c,
                            )
                        )

            # 7. Zephyr RTOS Threads Section (0x07C0)
            thd_off = SOF_TEL_OFF_THD_SEC - bias
            if thd_off + 32 + 32 * 24 <= len(tel2):
                t_cnt, t_drop, t_seq = struct.unpack_from("<HHI", tel2, thd_off + 8)
                snap.threads = []
                for t_i in range(min(32, t_cnt if t_cnt > 0 else 32)):
                    toff = thd_off + 32 + t_i * 24
                    tid, tcore, tprio, tst, tload, tstk, tflg, tchunks, tkcyc, tname_b = (
                        struct.unpack_from("<IBbBBBBHI8s", tel2, toff)
                    )
                    if tid == 0 and tload == 0 and tkcyc == 0 and tname_b[0] == 0:
                        continue
                    tname = tname_b.split(b"\x00", 1)[0].decode("ascii", errors="replace").strip()
                    snap.threads.append(
                        ThreadInfo(
                            thread_id=tid,
                            name=tname or f"thd_{t_i}",
                            core=tcore,
                            prio=tprio,
                            state=tst,
                            cpu_load_pct=tload / 2.55,
                            stack_usage_pct=tstk / 2.55,
                            flags=tflg,
                            stack_size_bytes=tchunks * 64,
                            total_exec_kcycles=tkcyc,
                        )
                    )

        # Parse PMW2 (MW3 8KB window) only when the PMW2 header is valid
        if len(pmw2) >= 8192:
            (mw3_magic,) = struct.unpack_from("<I", pmw2, SOF_TEL_MW3_HDR_OFFSET)
            if mw3_magic == SOF_TEL_MW3_MAGIC:
                snap.pmw2_present = True
                # Parse mod_cold[88] (16B each at 0x1200) and mod_hot[88] (4B each at 0x1080)
                cold_by_res: Dict[int, Tuple[int, int, int]] = {}
                for i in range(SOF_TEL_MW3_MAX_COMP_ITEMS):
                    coff = SOF_TEL_MW3_MOD_COLD_OFFSET + i * 16
                    c_res, c_heap, c_hwm, c_cpc = struct.unpack_from("<IIII", pmw2, coff)
                    if c_res not in (0, 0xFFFFFFFF):
                        cold_by_res[c_res] = (c_heap, c_hwm, c_cpc)

                pmw_comps: List[ComponentPerfItem] = []
                for i in range(SOF_TEL_MW3_MAX_COMP_ITEMS):
                    poff = i * SOF_TEL_MW3_COMP_PERF_STRIDE
                    (
                        res_id,
                        flags,
                        peak_k,
                        avg_k,
                        iters,
                        tot_cyc,
                        r_peak,
                        r_iters,
                        r_cyc,
                    ) = struct.unpack_from("<IIIIIQIQQ", pmw2, poff)
                    if res_id in (0, 0xFFFFFFFF):
                        continue
                    hoff = SOF_TEL_MW3_MOD_HOT_OFFSET + i * 4
                    cpc_v, xrun_v = struct.unpack_from("<HH", pmw2, hoff)
                    c_heap, c_hwm, c_cpc = cold_by_res.get(res_id, (0, 0, 0))
                    mod_id = res_id & 0xFFFF
                    inst_id = (res_id >> 16) & 0xFFFF
                    mname = self.lookup_module_name(mod_id)
                    pmw_comps.append(
                        ComponentPerfItem(
                            resource_id=res_id,
                            module_id=mod_id,
                            instance_id=inst_id,
                            module_name=mname,
                            core_id=0,
                            power_mode="DP" if (flags & 1) else "LL",
                            is_removed=bool((flags >> 31) & 1),
                            avg_kcps=avg_k,
                            peak_kcps=peak_k,
                            iterations=iters,
                            total_cycles=tot_cyc,
                            restricted_peak_cycles=r_peak,
                            restricted_iterations=r_iters,
                            restricted_cycles=r_cyc,
                            cpc_violations=cpc_v,
                            xrun_count=xrun_v,
                            heap_usage_bytes=c_heap,
                            heap_hwm_bytes=c_hwm,
                            configured_cpc=c_cpc,
                        )
                    )
                if pmw_comps:
                    snap.components = pmw_comps

                # Parse io_perf[128] at 0x1800 (12B each)
                snap.io_perf_items = []
                for i in range(SOF_TEL_MW3_MAX_IO_ITEMS):
                    ioff = SOF_TEL_MW3_IO_PERF_OFFSET + i * 12
                    ires, ipm, iuse = struct.unpack_from("<III", pmw2, ioff)
                    if ires not in (0, 0xFFFFFFFF) or iuse > 0:
                        snap.io_perf_items.append(IoPerfItem(ires, ipm, iuse))

    def synthesize_fallback_memory_and_tasks(self, snap: TelemetrySnapshot):
        """Populate SRAM totals from measured telemetry and build Unified DSP Task List."""
        hp_used_kb, hp_pwr_kb, hp_tot_kb = compute_sram_segment_metrics(snap.hpsram, 128.0)
        lp_used_kb, lp_pwr_kb, lp_tot_kb = compute_sram_segment_metrics(snap.lpsram, 64.0)

        snap.sram_used_kb = hp_used_kb + lp_used_kb
        snap.sram_powered_kb = hp_pwr_kb + lp_pwr_kb
        snap.sram_total_kb = hp_tot_kb + lp_tot_kb

        # Build Unified DSP Task List (snap.tasks)
        clock_khz = max(1.0, snap.dsp_clock_hz / 1000.0)
        tasks: List[DspTaskItem] = []

        # 1) Add Per-Core Scheduler / BaseFW tasks
        for ct in snap.cores:
            if not ct.enabled and ct.tick_count == 0 and ct.avg_kcps == 0:
                continue
            eff_kcps = ct.avg_kcps if ct.avg_kcps > 0 else ct.budget_kcps
            st_str = (
                "RUNNING"
                if (ct.ticks_per_sec > 0 or eff_kcps > 0)
                else ("IDLE" if ct.enabled else "GATED")
            )
            if ct.ll_overruns > 0 or ct.dp_deadline_misses > 0:
                st_str = "XRUN!"
            tasks.append(
                DspTaskItem(
                    task_id=f"core:{ct.core_id}",
                    name=f"core{ct.core_id}_ll_sched",
                    task_type="Core Sched",
                    core_id=ct.core_id,
                    status=st_str,
                    cpu_pct=ct.cpu_load_pct,
                    avg_kcps=eff_kcps,
                    peak_kcps=max(ct.peak_kcps, eff_kcps),
                    mem_used_kb=64.0 if ct.core_id == 0 else 16.0,
                    mem_limit_kb=128.0,
                    mem_desc=f"Systick {ct.last_time_elapsed_us:.1f}us (max {ct.max_time_elapsed_us:.1f}us)",
                    iterations=ct.tick_count,
                    xruns=ct.ll_overruns + ct.dp_deadline_misses,
                )
            )

        # 2) Add Active Audio Pipeline Component Tasks
        comp_by_res_id: Dict[int, ComponentPerfItem] = {}
        for comp in snap.components:
            comp_by_res_id[comp.resource_id] = comp
            if comp.module_id == 0:
                continue  # Already covered by core scheduler summary
            st_str = "REMOVED" if comp.is_removed else ("RUNNING" if comp.avg_kcps > 0 or comp.iterations > 0 else "READY")
            if comp.xrun_count > 0:
                st_str = "XRUN!"
            elif comp.cpc_violations > 0:
                st_str = "CPC_VIOL"
            mem_kb = comp.heap_usage_bytes / 1024.0 if comp.heap_usage_bytes > 0 else 0.0
            hwm_kb = comp.heap_hwm_bytes / 1024.0 if comp.heap_hwm_bytes > 0 else mem_kb
            mem_desc = f"Heap {mem_kb:.1f}/{hwm_kb:.1f}KB" if hwm_kb > 0 else "Heap N/A"
            tasks.append(
                DspTaskItem(
                    task_id=f"0x{comp.module_id:02x}:{comp.instance_id}",
                    name=f"{comp.module_name}:{comp.instance_id}",
                    task_type=f"{comp.power_mode} Module",
                    core_id=comp.core_id,
                    status=st_str,
                    cpu_pct=min(100.0, (comp.avg_kcps / clock_khz) * 100.0),
                    avg_kcps=comp.avg_kcps,
                    peak_kcps=comp.peak_kcps,
                    mem_used_kb=mem_kb,
                    mem_limit_kb=hwm_kb,
                    mem_desc=mem_desc,
                    iterations=comp.iterations,
                    xruns=comp.xrun_count + comp.cpc_violations,
                )
            )

        # 3) Add Zephyr RTOS Threads (if reported via TEL2)
        for thd in snap.threads:
            st_map = {0: "READY", 1: "RUNNING", 2: "WAITING", 3: "SUSPENDED", 4: "IDLE"}
            st_str = "IDLE" if (thd.flags & 1) else st_map.get(thd.state, "ACTIVE")
            stk_total_kb = max(1.0, thd.stack_size_bytes / 1024.0)
            stk_used_kb = stk_total_kb * (thd.stack_usage_pct / 100.0)
            kcps_est = int((thd.cpu_load_pct / 100.0) * clock_khz)
            tasks.append(
                DspTaskItem(
                    task_id=f"thd:{thd.thread_id}",
                    name=thd.name,
                    task_type="RTOS Thread",
                    core_id=thd.core,
                    status=st_str,
                    cpu_pct=thd.cpu_load_pct,
                    avg_kcps=kcps_est,
                    peak_kcps=kcps_est,
                    mem_used_kb=stk_used_kb,
                    mem_limit_kb=stk_total_kb,
                    mem_desc=f"Stack {thd.stack_usage_pct:.0f}% ({stk_total_kb:.1f}KB)",
                    iterations=thd.total_exec_kcycles,
                    xruns=0,
                )
            )

        # 4) Add Active DAI Gateways (using measured performance counters when available)
        io_kcps_by_id: Dict[int, int] = {
            io.resource_id: io.perf_usage for io in snap.io_perf_items
        }
        for gw in snap.gateways:
            dir_s = "RX" if gw.direction else "TX"
            st_str = "XRUN!" if gw.xrun_or_skip_count > 0 else ("RUNNING" if gw.state > 0 else "IDLE")
            buf_kb = gw.dma_buf_size / 1024.0 if gw.dma_buf_size > 0 else 0.0
            avail_kb = gw.dma_buf_avail_bytes / 1024.0
            gw_comp = comp_by_res_id.get(gw.comp_id)
            gw_avg_kcps = gw_comp.avg_kcps if gw_comp else io_kcps_by_id.get(gw.comp_id, 0)
            gw_peak_kcps = gw_comp.peak_kcps if gw_comp else gw_avg_kcps
            gw_cpu_pct = min(100.0, (gw_avg_kcps / clock_khz) * 100.0)
            tasks.append(
                DspTaskItem(
                    task_id=f"dai:{gw.slot_idx}",
                    name=f"{gw.type_name}{gw.index}_{dir_s}",
                    task_type="DAI Gateway",
                    core_id=0,
                    status=st_str,
                    cpu_pct=gw_cpu_pct,
                    avg_kcps=gw_avg_kcps,
                    peak_kcps=gw_peak_kcps,
                    mem_used_kb=avail_kb,
                    mem_limit_kb=buf_kb,
                    mem_desc=f"DMA ch{gw.dma_chan} ({avail_kb:.1f}/{buf_kb:.1f}KB)",
                    iterations=gw.total_kb_or_frames,
                    xruns=gw.xrun_or_skip_count,
                )
            )

        # 5) If no pipeline components or threads are active yet, show target-enumerated firmware modules
        if len(tasks) <= len(snap.cores) and snap.loaded_modules:
            for mid, mname in sorted(snap.loaded_modules.items())[:14]:
                if mid == 0:
                    continue
                tasks.append(
                    DspTaskItem(
                        task_id=f"mod:0x{mid:02x}",
                        name=mname,
                        task_type="FW Module",
                        core_id=0,
                        status="READY",
                        cpu_pct=0.0,
                        avg_kcps=0,
                        peak_kcps=0,
                        mem_used_kb=0.0,
                        mem_limit_kb=0.0,
                        mem_desc="Loaded",
                        iterations=0,
                        xruns=0,
                    )
                )

        snap.tasks = tasks

    def parse_composite_snapshot(self, raw_snap: bytes, wire_len: int = 0) -> TelemetrySnapshot:
        now = time.time()
        dt = max(0.001, now - self.prev_ts) if self.prev_ts > 0 else 0.1
        snap = TelemetrySnapshot(
            timestamp=now,
            connected=True,
            wire_bytes=wire_len if wire_len > 0 else len(raw_snap),
            raw_bytes=len(raw_snap),
        )

        cdev_info_sz = 716
        if len(raw_snap) < cdev_info_sz + 8:
            return snap

        self.parse_cdev_info_into(raw_snap[:cdev_info_sz], snap)
        flags_present, active_pcm = struct.unpack_from("<II", raw_snap, cdev_info_sz)
        snap.active_pcm_streams = active_pcm

        off = cdev_info_sz + 8
        fw_regs = raw_snap[off : off + 512]
        off += 512
        telem_slot = raw_snap[off : off + 512]
        off += 512
        perf_win3 = raw_snap[off : off + 4096]
        off += 4096

        (mem_len,) = struct.unpack_from("<I", raw_snap, off)
        off += 4
        mem_tlv = raw_snap[off : off + min(2048, mem_len)]
        off += 2048

        (pwr_len,) = struct.unpack_from("<I", raw_snap, off)
        off += 4
        pwr_tlv = raw_snap[off : off + min(256, pwr_len)]
        off += 256

        (ext_perf_len,) = struct.unpack_from("<I", raw_snap, off)
        off += 4
        ext_perf_tlv = raw_snap[off : off + min(4096, ext_perf_len)]
        off += 4096

        (mod_info_len,) = struct.unpack_from("<I", raw_snap, off)
        off += 4
        mod_info_tlv = raw_snap[off : off + min(4096, mod_info_len)]
        off += 4096

        tel2_slot = b""
        pmw2_win3 = b""
        if len(raw_snap) >= off + 4 + 4096 + 4 + 8192:
            (tel2_len,) = struct.unpack_from("<I", raw_snap, off)
            off += 4
            tel2_slot = raw_snap[off : off + min(4096, tel2_len)]
            off += 4096
            (pmw2_len,) = struct.unpack_from("<I", raw_snap, off)
            off += 4
            pmw2_win3 = raw_snap[off : off + min(8192, pmw2_len)]

        if (flags_present & SOF_TELEM_FL_MODULES_INFO_TLV) and mod_info_len > 0:
            self.parse_modules_info_tlv(mod_info_tlv)
        snap.loaded_modules = dict(self.cached_modules)

        got_hp_tlv = False
        got_lp_tlv = False
        if (flags_present & SOF_TELEM_FL_MEM_STATE_TLV) and mem_len > 0:
            got_hp_tlv, got_lp_tlv = self.parse_memory_state_tlv(mem_tlv)
            if got_hp_tlv and self.cached_hpsram:
                snap.hpsram = self.cached_hpsram
            if got_lp_tlv and self.cached_lpsram:
                snap.lpsram = self.cached_lpsram

        if (flags_present & SOF_TELEM_FL_PWR_STATE_TLV) and pwr_len > 0:
            self.parse_power_state_tlv(pwr_tlv, snap)
        elif self.cached_enabled_cores_mask > 0:
            snap.enabled_cores_mask |= self.cached_enabled_cores_mask

        if (flags_present & SOF_TELEM_FL_EXT_PERF_TLV) and ext_perf_len > 0:
            kcps_by_res = self._extract_kcps_records(perf_win3, pmw2_win3)
            period_us = self._extract_default_period_us(
                tel2_slot if len(tel2_slot) >= 512 else telem_slot
            )
            self.parse_ext_perf_tlv(ext_perf_tlv, kcps_by_res=kcps_by_res, period_us=period_us)

        # Parse Window 0 FW Regs
        if flags_present & SOF_TELEM_FL_FW_REGS:
            snap.fw_status, snap.lec, snap.fps, snap.lnec, snap.ltr = struct.unpack_from(
                "<IIIII", fw_regs, 0
            )

        # Parse Window 2 Telemetry Slot
        clock_khz = max(1, snap.dsp_clock_hz // 1000)
        snap.cores = []
        for cid in range(snap.num_cores):
            en = bool((snap.enabled_cores_mask >> cid) & 1)
            raw_budget = self.cached_core_kcps.get(cid, 0)
            if raw_budget >= 0xFFFFFF00 or raw_budget > clock_khz * 2 or snap.fw_state != 7:
                raw_budget = 0
            ct = CoreTelemetry(
                core_id=cid,
                enabled=en,
                budget_kcps=raw_budget,
            )
            slot_valid = False
            if (flags_present & SOF_TELEM_FL_TELEM_SLOT) and len(telem_slot) >= 4 + (cid + 1) * 32:
                (sep,) = struct.unpack_from("<I", telem_slot, 0)
                if sep in (0x0000C0DE, 0xDEC0AD0B) or sep != 0xFFFFFFFF:
                    slot_valid = True
                    (
                        t_cnt,
                        last_el,
                        max_el,
                        last_cc,
                        avg_u,
                        peak_u,
                        peak_4k,
                        peak_8k,
                    ) = struct.unpack_from("<IIIIIIII", telem_slot, 4 + cid * 32)
                    if t_cnt != 0xFFFFFFFF:
                        ct.tick_count = t_cnt
                        has_prev = cid in self.prev_ticks
                        prev_t = self.prev_ticks.get(cid, t_cnt)
                        if has_prev and t_cnt >= prev_t and self.prev_ts > 0:
                            ct.ticks_per_sec = (t_cnt - prev_t) / dt
                        self.prev_ticks[cid] = t_cnt

                        # Guard against idle-gap ccount wrap and stopped LL timer in SOF telemetry.c
                        if max_el > clock_khz:
                            max_el = last_el if last_el <= clock_khz else 0
                        if peak_u > clock_khz * 2 or (max_el > 0 and peak_u > max_el * 2):
                            peak_u = max_el
                        if peak_4k > clock_khz * 2 or (max_el > 0 and peak_4k > max_el * 2):
                            peak_4k = peak_u
                        if peak_8k > clock_khz * 2 or (max_el > 0 and peak_8k > max_el * 2):
                            peak_8k = peak_u

                        if has_prev:
                            is_idle = ct.ticks_per_sec == 0.0
                        else:
                            is_idle = (snap.active_pcm_streams == 0) and (ct.ticks_per_sec == 0.0)
                        if is_idle:
                            avg_u = 0
                            last_el = 0
                            ct.budget_kcps = 0
                        elif (
                            avg_u > clock_khz * 2
                            or (max_el > 0 and avg_u > max_el)
                            or (last_el > 0 and avg_u > last_el * 4)
                        ):
                            avg_u = last_el if last_el <= clock_khz else 0

                        if ct.budget_kcps > clock_khz * 2 or (max_el > 0 and ct.budget_kcps > max_el):
                            ct.budget_kcps = avg_u

                        ct.last_time_elapsed_cyc = last_el
                        ct.max_time_elapsed_cyc = max_el
                        ct.last_time_elapsed_us = last_el / (snap.dsp_clock_hz / 1e6)
                        ct.max_time_elapsed_us = max_el / (snap.dsp_clock_hz / 1e6)
                        ct.last_ccount = last_cc

                        ct.avg_kcps = avg_u
                        ct.peak_kcps = peak_u
                        ct.peak_4k_kcps = peak_4k
                        ct.peak_8k_kcps = peak_8k

                        eff_kcps = avg_u if avg_u > 0 else ct.budget_kcps
                        ct.cpu_load_pct = min(100.0, (eff_kcps / clock_khz) * 100.0)
                        ct.peak_load_pct = min(
                            100.0, (max(peak_u, eff_kcps) / clock_khz) * 100.0
                        )
            if not slot_valid and en and ct.budget_kcps > 0:
                if ct.budget_kcps >= 0xFFFFFF00 or ct.budget_kcps > clock_khz * 2 or snap.fw_state != 7:
                    ct.budget_kcps = 0
                ct.cpu_load_pct = min(100.0, (ct.budget_kcps / clock_khz) * 100.0)
                ct.peak_load_pct = ct.cpu_load_pct

            snap.cores.append(ct)

        # Parse legacy Window 3 Performance Measurements Window (ADSP_PMW)
        win3_items: List[ComponentPerfItem] = []
        if flags_present & SOF_TELEM_FL_PERF_WIN3:
            off3 = 0
            while off3 + 32 <= len(perf_win3):
                res_id, flags, peak_kcps, avg_kcps, iters, cycles = struct.unpack_from(
                    "<IIIIQQ", perf_win3, off3
                )
                off3 += 32
                if res_id in (0, 0xFFFFFFFF):
                    break
                mod_id = res_id & 0xFFFF
                inst_id = (res_id >> 16) & 0xFFFF
                mname = self.lookup_module_name(mod_id)
                win3_items.append(
                    ComponentPerfItem(
                        resource_id=res_id,
                        module_id=mod_id,
                        instance_id=inst_id,
                        module_name=mname,
                        core_id=0,
                        power_mode="DP" if (flags & 1) else "LL",
                        is_removed=bool((flags >> 1) & 1),
                        avg_kcps=avg_kcps if avg_kcps <= clock_khz * 2 else 0,
                        peak_kcps=peak_kcps if peak_kcps <= clock_khz * 2 else 0,
                        iterations=iters,
                        total_cycles=cycles,
                    )
                )

        snap.components = win3_items if win3_items else list(self.cached_ext_perf)

        # Parse Extended TEL2 (MW2 Slot 1) and PMW2 (MW3) if present
        if tel2_slot or pmw2_win3:
            self.parse_tel2_and_pmw2(
                tel2_slot,
                pmw2_win3,
                snap,
                got_hp_tlv=got_hp_tlv,
                got_lp_tlv=got_lp_tlv,
            )

        if snap.hpsram.total_banks == 0 and self.cached_hpsram:
            snap.hpsram = self.cached_hpsram
        if snap.lpsram.total_banks == 0 and self.cached_lpsram:
            snap.lpsram = self.cached_lpsram

        for it in snap.components:
            if it.avg_kcps > clock_khz * 2:
                it.avg_kcps = snap.cores[0].avg_kcps if snap.cores else 0
            if it.peak_kcps > clock_khz * 2:
                it.peak_kcps = snap.cores[0].peak_kcps if snap.cores else 0
            if it.module_id == 0 and it.instance_id < len(snap.cores):
                ct = snap.cores[it.instance_id]
                if it.avg_kcps == 0:
                    it.avg_kcps = ct.avg_kcps if ct.avg_kcps > 0 else ct.budget_kcps
                if it.peak_kcps == 0:
                    it.peak_kcps = ct.peak_kcps if ct.peak_kcps > 0 else it.avg_kcps
                if it.iterations == 0:
                    it.iterations = ct.tick_count
                if it.total_cycles <= 1:
                    it.total_cycles = ct.last_ccount

        self.synthesize_fallback_memory_and_tasks(snap)
        self.prev_ts = now
        return snap


def _split_ssh_tokens(val: str) -> List[str]:
    try:
        return shlex.split(val, comments=True)
    except ValueError:
        return [tok.strip("\"'") for tok in val.split() if tok.strip("\"'")]


def _resolve_ssh_hostnames(host: str) -> List[str]:
    """Return connection candidates for *host*, honoring ~/.ssh/config HostName aliases."""
    candidates: List[str] = []
    ssh_cfg = os.path.expanduser("~/.ssh/config")
    if host and os.path.isfile(ssh_cfg):
        try:
            in_match = False
            stanza_matches = False
            matched_hostname: Optional[str] = None
            with open(ssh_cfg, "r", encoding="utf-8", errors="ignore") as fp:
                for raw in fp:
                    line = raw.strip()
                    if not line or line.startswith("#"):
                        continue
                    parts = re.split(r"[\s=]+", line, maxsplit=1)
                    if len(parts) < 2:
                        continue
                    key, val = parts[0].lower(), parts[1].strip()
                    if key == "host":
                        if stanza_matches and matched_hostname:
                            break
                        in_match = False
                        matched_hostname = None
                        pats = _split_ssh_tokens(val)
                        pos = [p for p in pats if not p.startswith("!") and p != "*"]
                        neg = [p[1:] for p in pats if p.startswith("!")]
                        stanza_matches = any(fnmatch.fnmatchcase(host, p) for p in pos) and not any(
                            fnmatch.fnmatchcase(host, n) for n in neg
                        )
                    elif key == "match":
                        if stanza_matches and matched_hostname:
                            break
                        in_match = True
                        stanza_matches = False
                    elif not in_match and stanza_matches and key == "hostname" and not matched_hostname:
                        tokens = _split_ssh_tokens(val)
                        if tokens:
                            matched_hostname = tokens[0].strip("\"'")
            if stanza_matches and matched_hostname and matched_hostname not in candidates:
                candidates.append(matched_hostname)
        except OSError:
            pass
    if host and host not in candidates:
        candidates.append(host)
    return candidates


# -----------------------------------------------------------------------------
# Remote TCP Network Backend (connects to sof_remote_server)
# -----------------------------------------------------------------------------
class RemoteTcpBackend:
    def __init__(self, host: str, port: int = SOF_NET_DEFAULT_PORT):
        self.host = host
        self.port = port
        self.sock: Optional[socket.socket] = None
        self.req_id = 1
        self.parser = TelemetryParser()
        self.poll_counter = 0
        self.last_wire_len = 0
        self.is_read_only = False
        self.transport_label = f"Remote ({host}:{port})"
        self.last_error = ""
        self.last_note = ""

    def connect(self) -> bool:
        self.close()
        for target_host in _resolve_ssh_hostnames(self.host):
            try:
                s = socket.create_connection((target_host, self.port), timeout=2.5)
                s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                self.sock = s
                return True
            except Exception:
                self.sock = None
        return False

    def close(self):
        if self.sock:
            try:
                self.sock.close()
            except Exception:
                pass
            self.sock = None

    def _recv_exact(self, n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("Remote socket closed")
            buf.extend(chunk)
        return bytes(buf)

    def rpc(self, opcode: int, payload: bytes = b"") -> Tuple[int, bytes]:
        if not self.sock and not self.connect():
            return -107, b""
        rid = self.req_id
        self.req_id += 1
        hdr = struct.pack(
            "<IHHIIi",
            SOF_NET_MAGIC,
            SOF_NET_VERSION,
            opcode | SOF_NET_OP_FLAG_COMPRESSED,
            rid,
            len(payload),
            0,
        )
        try:
            self.sock.sendall(hdr + payload)
            rhdr = self._recv_exact(20)
            magic, ver, rop, rrid, plen, status = struct.unpack("<IHHIIi", rhdr)
            rdata = self._recv_exact(plen) if plen > 0 else b""
            self.last_wire_len = plen
            if (rop & SOF_NET_OP_FLAG_COMPRESSED) and len(rdata) >= 8:
                decomp = sof_net_decompress(rdata)
                if decomp:
                    rdata = decomp
            return status, rdata
        except Exception:
            self.close()
            return -104, b""

    def poll_telemetry(self, force_full: bool = False, wake_dsp: bool = False) -> TelemetrySnapshot:
        qmask = (
            SOF_TELEM_FL_FW_REGS
            | SOF_TELEM_FL_TELEM_SLOT
            | SOF_TELEM_FL_EXT_PERF_TLV
            | SOF_TELEM_FL_TEL2_SLOT
            | SOF_TELEM_FL_PMW2_WIN3
        )
        if force_full or (self.poll_counter % 10 == 0):
            qmask |= (
                SOF_TELEM_FL_MEM_STATE_TLV
                | SOF_TELEM_FL_PWR_STATE_TLV
                | SOF_TELEM_FL_EXT_PERF_TLV
                | SOF_TELEM_FL_MODULES_INFO_TLV
            )
        self.poll_counter += 1
        flags = SOF_TELEM_FL_COMPRESS | (SOF_TELEM_FL_WAKE_DSP if wake_dsp else 0)
        req = struct.pack("<II", qmask, flags)
        status, data = self.rpc(SOF_NET_OP_TELEM_SNAPSHOT, req)
        if status != 0 or not data:
            return TelemetrySnapshot(timestamp=time.time(), connected=False)
        return self.parser.parse_composite_snapshot(data, wire_len=self.last_wire_len)

    def win_read(
        self,
        win_id: int,
        offset: int = 0,
        size: int = 256,
        slot_type: int = 0,
        slot_index: int = 0,
        wake_dsp: bool = False,
    ) -> Tuple[int, bytes]:
        flags = 1 if wake_dsp else 0
        req = struct.pack("<IIIIII", win_id, slot_type, slot_index, offset, size, flags)
        return self.rpc(SOF_NET_OP_WIN_READ, req)

    def pm_control(self, op: int, core_id: int = 0) -> Tuple[int, dict]:
        req = struct.pack("<IIIIIIII", op, core_id, 0, 0, 0, 0, 0, 0)
        st, data = self.rpc(SOF_NET_OP_PM_CTL, req)
        if len(data) >= 32:
            _, _, fw_st, pwr_st, pm_act, cmask, hold, _ = struct.unpack_from(
                "<IIIIIIII", data, 0
            )
            return st, {
                "fw_state": fw_st,
                "dsp_power_state": pwr_st,
                "pm_runtime_active": bool(pm_act),
                "enabled_cores_mask": cmask,
                "fd_holding_d0": bool(hold),
            }
        return st, {}

    def set_perf_measurement_state(self, state_val: int) -> int:
        if state_val == 2:
            p0 = struct.pack("<IIIIII", 0, 0, IPC4_PERF_MEASUREMENTS_STATE, 1, 4, 0) + struct.pack("<I", 0)
            self.rpc(SOF_NET_OP_IPC_LARGE_CFG, p0)
        payload = struct.pack("<IIIIII", 0, 0, IPC4_PERF_MEASUREMENTS_STATE, 1, 4, 0) + struct.pack(
            "<I", state_val
        )
        st, _ = self.rpc(SOF_NET_OP_IPC_LARGE_CFG, payload)
        return st

    def load_llext(self, file_bytes: bytes, lib_id: int = 0, mode: int = 1, mod_name: str = "mod") -> Tuple[int, int, int, str]:
        mname_b = mod_name.encode("ascii", errors="ignore")[:63].ljust(64, b"\x00")
        issue_shell = 1 if mode == 0 else 0
        req_hdr = struct.pack("<IIII64s", mode, lib_id, len(file_bytes), issue_shell, mname_b)
        st, rdata = self.rpc(SOF_NET_OP_LLEXT_LOAD, req_hdr + file_bytes)
        if len(rdata) >= 520:
            out_lib_id, fw_st, sh_out = struct.unpack_from("<Ii512s", rdata, 0)
            return st, out_lib_id, fw_st, sh_out.split(b"\x00", 1)[0].decode("utf-8", errors="replace")
        return st, lib_id, -1, ""

    def exec_shell(self, cmd: str, timeout_ms: int = 800) -> Tuple[int, str]:
        cmd_b = cmd.encode("utf-8") + b"\x00"
        req = struct.pack("<II", timeout_ms, len(cmd_b)) + cmd_b
        st, rdata = self.rpc(SOF_NET_OP_SHELL_EXEC, req)
        return st, rdata.decode("utf-8", errors="replace")

    def query_probes(self, active_only: bool = False) -> Tuple[int, List[dict]]:
        op = SOF_PROBE_OP_INFO_ACTIVE if active_only else SOF_PROBE_OP_INFO_AVAILABLE
        req = struct.pack("<IIII", op, 0, 0, 64)
        st, rdata = self.rpc(SOF_NET_OP_PROBE_CTL, req)
        pts = []
        if st == 0 and len(rdata) >= 16:
            _, _, _, count = struct.unpack_from("<IIII", rdata, 0)
            off = 16
            for _ in range(min(count, 64)):
                if off + 48 > len(rdata):
                    break
                bid, purp, stag, _, wname = struct.unpack_from("<IIII32s", rdata, off)
                off += 48
                pts.append(
                    {
                        "buffer_id": bid,
                        "purpose": purp,
                        "stream_tag": stag,
                        "widget_name": wname.split(b"\x00", 1)[0].decode("ascii", errors="replace"),
                    }
                )
        return st, pts

    def pcm_control(
        self,
        op: int,
        device: str = "hw:0,0",
        freq_or_ms: int = 1000,
        api_backend: int = SOF_AUDIO_API_ALSA,
        fmt_id: int = 0,
    ) -> Tuple[int, dict, bytes]:
        dev_b = device.encode("ascii", errors="ignore")[:31].ljust(32, b"\x00")
        req = struct.pack(
            "<I32sIIIIIIIII",
            op,
            dev_b,
            48000,
            2,
            freq_or_ms,
            freq_or_ms,
            0,
            api_backend,
            fmt_id,
            1024,
            4,
        )
        st, rdata = self.rpc(SOF_NET_OP_PCM_CTL, req)
        if len(rdata) >= 80:
            tone_run, adev, rate, ch, freq, frames, rms, peak, dsz, api_u, fmt_u, xruns = (
                struct.unpack_from("<I32sIIIQIIIIII", rdata, 0)
            )
            pcm_bytes = rdata[80 : 80 + dsz] if dsz > 0 else b""
            return st, {
                "tone_running": bool(tone_run),
                "device": adev.split(b"\x00", 1)[0].decode("ascii", errors="replace"),
                "rate": rate,
                "channels": ch,
                "freq_hz": freq,
                "frames_played": frames,
                "rms_level": rms,
                "peak_level": peak,
                "api_used": api_u,
                "format": fmt_u,
                "xruns": xruns,
            }, pcm_bytes
        return st, {}, b""

    def query_audio_graph(self, card_id: int = 0, api_backend: int = SOF_AUDIO_API_ALSA) -> dict:
        result = {
            "cards": [],
            "pcm_nodes": [],
            "pcm_caps": {},
            "dapm_hdr": {},
            "components": [],
            "dapm_nodes": [],
            "dapm_edges": [],
            "dpcm_links": [],
            "kcontrols": [],
        }

        # 1. Card & PCM stream list
        st, cdata = self.rpc(SOF_NET_OP_CARD_LIST)
        if st == 0 and len(cdata) >= 8:
            num_cards, num_nodes = struct.unpack_from("<II", cdata, 0)
            off = 8
            card_sz = 404
            for _ in range(num_cards):
                if off + card_sz > len(cdata):
                    break
                cid, id_b, drv_b, nm_b, lnm_b, mix_b, tplg_b, npcm, ncomp, nkctl, nact = (
                    struct.unpack_from("<I32s32s64s96s64s96sIIII", cdata, off)
                )
                off += card_sz
                result["cards"].append({
                    "card_id": cid,
                    "id": id_b.split(b"\x00", 1)[0].decode("utf-8", errors="replace"),
                    "driver": drv_b.split(b"\x00", 1)[0].decode("utf-8", errors="replace"),
                    "name": nm_b.split(b"\x00", 1)[0].decode("utf-8", errors="replace"),
                    "longname": lnm_b.split(b"\x00", 1)[0].decode("utf-8", errors="replace"),
                    "tplg_file": tplg_b.split(b"\x00", 1)[0].decode("utf-8", errors="replace"),
                    "num_pcm_streams": npcm,
                    "num_compr_streams": ncomp,
                    "num_kcontrols": nkctl,
                    "active_streams": nact,
                })
            node_sz = 232
            for _ in range(num_nodes):
                if off + node_sz > len(cdata):
                    break
                (
                    cid,
                    did,
                    sdir,
                    is_comp,
                    id_b,
                    nm_b,
                    scnt,
                    savail,
                    st_b,
                    is_run,
                    opid,
                    afmt_b,
                    arate,
                    ach,
                    psize,
                    bsize,
                    hw_ptr,
                    appl_ptr,
                    dly,
                    avail,
                ) = struct.unpack_from("<IIII64s64sII16sII16sIIIIQQII", cdata, off)
                off += node_sz
                result["pcm_nodes"].append({
                    "card_id": cid,
                    "device_id": did,
                    "direction": sdir,
                    "is_compress": bool(is_comp),
                    "id": id_b.split(b"\x00", 1)[0].decode("utf-8", errors="replace"),
                    "name": nm_b.split(b"\x00", 1)[0].decode("utf-8", errors="replace"),
                    "state": st_b.split(b"\x00", 1)[0].decode("utf-8", errors="replace"),
                    "is_running": bool(is_run),
                    "active_format": afmt_b.split(b"\x00", 1)[0].decode("utf-8", errors="replace"),
                    "active_rate": arate,
                    "active_channels": ach,
                    "period_size": psize,
                    "buffer_size": bsize,
                    "delay_frames": dly,
                    "hw_ptr": hw_ptr,
                })

        # 2. PCM Capabilities
        creq = struct.pack("<IIII", card_id, 0xFFFFFFFF, 0x07, api_backend)
        st, cap_data = self.rpc(SOF_NET_OP_PCM_CAPS, creq)
        if st == 0 and len(cap_data) >= 8:
            num_entries, api_u = struct.unpack_from("<II", cap_data, 0)
            off = 8
            cap_sz = 508
            for _ in range(num_entries):
                if off + cap_sz > len(cap_data):
                    break
                (
                    cid,
                    did,
                    sdir,
                    is_comp,
                    api_used,
                    cst,
                    id_b,
                    nm_b,
                    fmask,
                    amask,
                    rmask,
                    rmin,
                    rmax,
                    chmin,
                    chmax,
                    sbmin,
                    sbmax,
                    psmin,
                    psmax,
                    pbmin,
                    pbmax,
                    pmin,
                    pmax,
                    bsmin,
                    bsmax,
                    bbmin,
                    bbmax,
                ) = struct.unpack_from("<IIIIIi64s64sQIIIIIIIIIIIIIIIIII", cap_data, off)
                fmt_s, rate_s = struct.unpack_from("<96s96s", cap_data, off + cap_sz - 192)
                off += cap_sz
                result["pcm_caps"][(cid, did, sdir)] = {
                    "formats_str": fmt_s.split(b"\x00", 1)[0].decode("utf-8", errors="replace"),
                    "rates_str": rate_s.split(b"\x00", 1)[0].decode("utf-8", errors="replace"),
                    "rate_min": rmin,
                    "rate_max": rmax,
                    "channels_min": chmin,
                    "channels_max": chmax,
                    "period_size_min": psmin,
                    "period_size_max": psmax,
                    "buffer_size_min": bsmin,
                    "buffer_size_max": bsmax,
                    "api_used": api_used,
                }

        # 3. DAPM Graph
        dreq = struct.pack("<II", card_id, 0)
        st, gdata = self.rpc(SOF_NET_OP_DAPM_GRAPH, dreq)
        if st == 0 and len(gdata) >= 188:
            cid, cname_b, tplg_b, ncomp, nnodes, npow, nedges, nact_e, ndpcm = (
                struct.unpack_from("<I64s96sIIIIII", gdata, 0)
            )
            result["dapm_hdr"] = {
                "card_id": cid,
                "card_name": cname_b.split(b"\x00", 1)[0].decode("utf-8", errors="replace"),
                "tplg_file": tplg_b.split(b"\x00", 1)[0].decode("utf-8", errors="replace"),
                "num_components": ncomp,
                "num_nodes": nnodes,
                "num_powered_nodes": npow,
                "num_edges": nedges,
                "num_active_edges": nact_e,
                "num_dpcm_links": ndpcm,
            }
            off = 188
            comp_sz = 76
            for _ in range(ncomp):
                if off + comp_sz > len(gdata):
                    break
                nm_b, bias_b, b_lvl, wcnt, pcnt = struct.unpack_from("<48s16sIII", gdata, off)
                off += comp_sz
                result["components"].append({
                    "name": nm_b.split(b"\x00", 1)[0].decode("utf-8", errors="replace"),
                    "bias_str": bias_b.split(b"\x00", 1)[0].decode("utf-8", errors="replace"),
                    "bias_level": b_lvl,
                    "widget_count": wcnt,
                    "powered_count": pcnt,
                })

            dnode_fmt = "<I64s48s24sIIII48siIiHHHHIIII48s48s"
            dnode_sz = struct.calcsize(dnode_fmt)
            for _ in range(nnodes):
                if off + dnode_sz > len(gdata):
                    break
                (
                    nid,
                    nm_b,
                    cmp_b,
                    wt_b,
                    pwr,
                    in_ep,
                    out_ep,
                    sact,
                    snm_b,
                    reg,
                    mask,
                    pipe_id,
                    lcol,
                    lrow,
                    nkctl,
                    _rsvd,
                    kn0,
                    kn1,
                    kn2,
                    kn3,
                    kname0_b,
                    kname1_b,
                ) = struct.unpack_from(dnode_fmt, gdata, off)
                off += dnode_sz
                result["dapm_nodes"].append({
                    "node_id": nid,
                    "name": nm_b.split(b"\x00", 1)[0].decode("utf-8", errors="replace"),
                    "component": cmp_b.split(b"\x00", 1)[0].decode("utf-8", errors="replace"),
                    "widget_type": wt_b.split(b"\x00", 1)[0].decode("utf-8", errors="replace"),
                    "power": pwr,
                    "in_ep": in_ep,
                    "out_ep": out_ep,
                    "stream_active": bool(sact),
                    "stream_name": snm_b.split(b"\x00", 1)[0].decode("utf-8", errors="replace"),
                    "pipeline_id": pipe_id,
                    "layout_col": lcol,
                    "layout_row": lrow,
                    "num_kcontrols": nkctl,
                    "kcontrol_numids": [x for x in (kn0, kn1, kn2, kn3) if x > 0],
                    "kcontrol_names": [
                        x.split(b"\x00", 1)[0].decode("utf-8", errors="replace")
                        for x in (kname0_b, kname1_b)
                        if x.split(b"\x00", 1)[0]
                    ],
                })

            dedge_fmt = "<Iii48s48s32s32s48sII"
            dedge_sz = struct.calcsize(dedge_fmt)
            for _ in range(nedges):
                if off + dedge_sz > len(gdata):
                    break
                eid, sid, did, snm_b, dnm_b, sc_b, dc_b, ctl_b, knid, act = (
                    struct.unpack_from(dedge_fmt, gdata, off)
                )
                off += dedge_sz
                result["dapm_edges"].append({
                    "edge_id": eid,
                    "src_node_id": sid,
                    "dst_node_id": did,
                    "src_name": snm_b.split(b"\x00", 1)[0].decode("utf-8", errors="replace"),
                    "dst_name": dnm_b.split(b"\x00", 1)[0].decode("utf-8", errors="replace"),
                    "control_name": ctl_b.split(b"\x00", 1)[0].decode("utf-8", errors="replace"),
                    "kcontrol_numid": knid,
                    "active": bool(act),
                })

            dpcm_sz = 384
            for _ in range(ndpcm):
                if off + dpcm_sz > len(gdata):
                    break
                fe_b, fdir, st_b, fmt_b, fch, frt, nbe = struct.unpack_from(
                    "<48sI16s16sIII", gdata, off
                )
                off += dpcm_sz
                result["dpcm_links"].append({
                    "fe_name": fe_b.split(b"\x00", 1)[0].decode("utf-8", errors="replace"),
                    "direction": fdir,
                    "state": st_b.split(b"\x00", 1)[0].decode("utf-8", errors="replace"),
                    "format": fmt_b.split(b"\x00", 1)[0].decode("utf-8", errors="replace"),
                    "channels": fch,
                    "rate": frt,
                    "num_backends": nbe,
                })

        # 4. Kcontrol List with Graph Anchors
        kreq = struct.pack("<II", card_id, api_backend)
        st, kdata = self.rpc(SOF_NET_OP_KCTL_LIST, kreq)
        if st == 0 and len(kdata) >= 12:
            _, api_u, nk = struct.unpack_from("<III", kdata, 0)
            off = 12
            khead_fmt = "<III12sIII64sI12sI12sIqqqIiiII"
            khead_sz = struct.calcsize(khead_fmt)
            kanc_fmt = "<Iii64s48siHH"
            kanc_sz = struct.calcsize(kanc_fmt)
            kinfo_sz = khead_sz + 192 + 64 + kanc_sz
            for _ in range(nk):
                if off + kinfo_sz > len(kdata):
                    break
                (
                    cid,
                    numid,
                    iface,
                    if_b,
                    dev,
                    subdev,
                    idx,
                    nm_b,
                    ktype,
                    tstr_b,
                    amask,
                    astr_b,
                    cnt,
                    min_v,
                    max_v,
                    step_v,
                    has_db,
                    db_min,
                    db_step,
                    db_mute,
                    nenums,
                ) = struct.unpack_from(khead_fmt, kdata, off)
                v_off = off + khead_sz + 192
                v0, v1, v2, v3, v4, v5, v6, v7 = struct.unpack_from("<qqqqqqqq", kdata, v_off)
                a_off = v_off + 64
                anc_type, t_nid, t_eid, tw_b, tc_b, pipe_id, lcol, lrow = struct.unpack_from(
                    kanc_fmt, kdata, a_off
                )
                off += kinfo_sz
                result["kcontrols"].append({
                    "numid": numid,
                    "iface_str": if_b.split(b"\x00", 1)[0].decode("utf-8", errors="replace"),
                    "device": dev,
                    "index": idx,
                    "name": nm_b.split(b"\x00", 1)[0].decode("utf-8", errors="replace"),
                    "type": ktype,
                    "type_str": tstr_b.split(b"\x00", 1)[0].decode("utf-8", errors="replace"),
                    "access_str": astr_b.split(b"\x00", 1)[0].decode("utf-8", errors="replace"),
                    "count": cnt,
                    "min_val": min_v,
                    "max_val": max_v,
                    "has_db_scale": bool(has_db),
                    "db_min_cdb": db_min,
                    "db_step_cdb": db_step,
                    "values": [v0, v1, v2, v3, v4, v5, v6, v7][: max(1, min(cnt, 8))],
                    "anchor_type": anc_type,
                    "target_widget": tw_b.split(b"\x00", 1)[0].decode("utf-8", errors="replace"),
                    "target_component": tc_b.split(b"\x00", 1)[0].decode("utf-8", errors="replace"),
                    "pipeline_id": pipe_id,
                    "layout_col": lcol,
                    "layout_row": lrow,
                })

        return result

    def large_cfg_get(
        self, param_id: int, module_id: int = 0, instance_id: int = 0, max_size: int = 8192
    ) -> Tuple[int, bytes]:
        """Execute read-only SOF_NET_OP_IPC_LARGE_CFG GET request."""
        req = struct.pack("<IIIIII", module_id, instance_id, param_id, 0, max_size, 0)
        return self.rpc(SOF_NET_OP_IPC_LARGE_CFG, req)

    def query_running_fw_version(self) -> str:
        """Query the running SOF firmware version string from remote target info."""
        if not self.sock and not self.connect():
            return ""
        st, rdata = self.rpc(SOF_NET_OP_GET_INFO)
        if st == 0 and len(rdata) >= 40:
            maj, min_v, mic, bld = struct.unpack_from("<HHHH", rdata, 32)
            if (maj, min_v, mic, bld) != (0, 0, 0, 0):
                return f"{maj}.{min_v}.{mic}.{bld}"
        return ""

    def query_dsp_modules(self, wake_dsp: bool = False) -> Dict[str, Any]:
        """Query live DSP-resident libraries and module manifests via IPC4_LIBRARIES/MODULES_INFO_GET."""
        if not self.sock and not self.connect():
            return {
                "dsp_available": False,
                "dsp_status": "remote target disconnected",
                "libraries": [],
                "modules": [],
            }
        temp_hold = False
        if wake_dsp:
            st_q, q_res = self.pm_control(SOF_PM_OP_QUERY)
            if st_q == 0 and not q_res.get("fd_holding_d0", False):
                st_w, _ = self.pm_control(SOF_PM_OP_WAKE_HOLD)
                if st_w == 0:
                    temp_hold = True
        try:
            st_l, libs_raw = self.large_cfg_get(IPC4_LIBRARIES_INFO_GET, max_size=4096)
            libs = parse_ipc4_libraries_info(libs_raw) if st_l == 0 and libs_raw else []
            st_m, mods_raw = self.large_cfg_get(IPC4_MODULES_INFO_GET, max_size=8192)
            if st_m == 0 and mods_raw:
                mods = parse_ipc4_modules_info(mods_raw, libs)
                return {
                    "dsp_available": True,
                    "dsp_status": f"live IPC4 query ({len(mods)} modules across {len(libs) or 1} libs)",
                    "libraries": libs,
                    "modules": mods,
                }
            # Fallback to snapshot probe (detects D3 vs missing CDEV cleanly)
            snap = self.poll_telemetry(force_full=True, wake_dsp=wake_dsp)
            if not snap.connected:
                return {
                    "dsp_available": False,
                    "dsp_status": "remote target disconnected",
                    "libraries": libs,
                    "modules": [],
                }
            if not snap.pm_runtime_active or snap.fw_state != 7:
                return {
                    "dsp_available": False,
                    "dsp_status": f"DSP suspended/not ready (fw_state={snap.fw_state_name}, pass --wake)",
                    "libraries": libs,
                    "modules": [],
                }
            return {
                "dsp_available": False,
                "dsp_status": f"IPC4_MODULES_INFO_GET failed (st={st_m})",
                "libraries": libs,
                "modules": [],
            }
        finally:
            if temp_hold:
                self.pm_control(SOF_PM_OP_RELEASE_HOLD)

    def query_fs_modules(
        self,
        sof_version: str = "",
        extra_dirs: Sequence[str] = (),
        include_all_versions: bool = False,
    ) -> Dict[str, Any]:
        """Fetch FS module inventory from remote DUT via SOF_NET_OP_FS_MODULES."""
        flags = 1 if include_all_versions else 0
        ver_b = (sof_version or "").encode("utf-8", errors="ignore")[:31].ljust(32, b"\x00")
        dir_arg = extra_dirs[0] if extra_dirs else ""
        dir_b = dir_arg.encode("utf-8", errors="ignore")[:255].ljust(256, b"\x00")
        req = struct.pack("<I32s256s", flags, ver_b, dir_b)
        st, rdata = self.rpc(SOF_NET_OP_FS_MODULES, req)
        hdr_fmt = "<II128s64s128s32s256s"
        hdr_sz = struct.calcsize(hdr_fmt)
        ent_fmt = "<16s40s32s16s256sBBBBBB2xIIHHI"
        ent_sz = struct.calcsize(ent_fmt)
        if st != 0 or len(rdata) < hdr_sz:
            local_fallback: Optional[Dict[str, Any]] = None
            if extra_dirs and any(os.path.exists(d) for d in extra_dirs):
                local_fallback = scan_fs_modules(
                    extra_dirs=extra_dirs,
                    sof_version=sof_version,
                    include_all_versions=include_all_versions,
                )
            if local_fallback is not None:
                local_fallback["supported"] = True
                return local_fallback
            return {
                "supported": False,
                "active_fw_path": "",
                "active_fw_name": "",
                "active_lib_path": "",
                "requested_version": sof_version,
                "available_versions": [],
                "scanned_roots": [],
                "files_count": 0,
                "modules": [],
                "error_status": st,
            }

        num_files, num_mods, fw_p, fw_n, lib_p, fw_v, avail_v = struct.unpack_from(
            hdr_fmt, rdata, 0
        )
        def _cstr(raw_b: bytes) -> str:
            return raw_b.split(b"\x00", 1)[0].decode("utf-8", errors="replace")

        avail_list = [v for v in _cstr(avail_v).split(",") if v]
        mods: List[Dict[str, Any]] = []
        off = hdr_sz
        for _ in range(num_mods):
            if off + ent_sz > len(rdata):
                break
            (
                nm_b,
                uu_b,
                mv_b,
                apiv_b,
                fp_b,
                src_kind,
                has_sym,
                load_t,
                dom_bits,
                umode,
                lcode,
                eidx,
                fw_fl,
                imax,
                ibss,
                aff,
            ) = struct.unpack_from(ent_fmt, rdata, off)
            off += ent_sz
            fp_s = _cstr(fp_b)
            dom_s = "LL+DP" if dom_bits == 3 else ("DP" if dom_bits == 2 else ("LL" if dom_bits == 1 else ""))
            is_llext = src_kind == 1
            mods.append(
                {
                    "name": _cstr(nm_b),
                    "uuid": _cstr(uu_b),
                    "entry_index": eidx,
                    "fw_version": _cstr(mv_b),
                    "fw_image_flags": fw_fl,
                    "mod_api_version": _cstr(apiv_b),
                    "source_kind": "llext" if is_llext else "ri",
                    "source": "llext" if is_llext else "builtin",
                    "file_name": os.path.basename(fp_s),
                    "library_name": os.path.basename(fp_s),
                    "fs_path": fp_s,
                    "uuid_symlink": bool(has_sym),
                    "load_type": load_t,
                    "domain": dom_s,
                    "user_mode": bool(umode),
                    "lib_code": bool(lcode),
                    "instance_max_count": imax,
                    "instance_bss_size": ibss,
                    "affinity_mask": aff,
                }
            )
        return {
            "supported": True,
            "active_fw_path": _cstr(fw_p),
            "active_fw_name": _cstr(fw_n),
            "active_lib_path": _cstr(lib_p),
            "active_fw_version": _cstr(fw_v),
            "requested_version": sof_version,
            "available_versions": avail_list,
            "scanned_roots": [_cstr(fw_p), _cstr(lib_p)] if (_cstr(fw_p) or _cstr(lib_p)) else [],
            "files_count": num_files,
            "modules": mods,
        }

    def query_module_inventory(
        self,
        scope: str = "all",
        sof_version: str = "",
        extra_dirs: Sequence[str] = (),
        wake_dsp: bool = False,
        include_all_versions: bool = False,
    ) -> Dict[str, Any]:
        """Fetch and reconcile FS + DSP-resident module inventory from remote target."""
        return gather_module_inventory(
            self,
            scope=scope,
            sof_version=sof_version,
            extra_dirs=extra_dirs,
            wake_dsp=wake_dsp,
            include_all_versions=include_all_versions,
        )


# -----------------------------------------------------------------------------
# Local Character Device Backend (/dev/sof-dsp0 direct ioctl or debugfs/sysfs)
# -----------------------------------------------------------------------------
def _ioc(dir_bits: int, magic: int, nr: int, size: int) -> int:
    return (dir_bits << 30) | (size << 16) | (magic << 8) | nr


SOF_CDEV_ABI_VERSION = 0x00010000

SOF_CDEV_WIN_FW_REGS = 0
SOF_CDEV_WIN_OUTBOX = 1
SOF_CDEV_WIN_DEBUG = 2
SOF_CDEV_WIN_PERF = 3
SOF_CDEV_WIN_BY_SLOT_TYPE = 0xFF

SOF_CDEV_IOC_MAGIC = ord("S")
SOF_IOC_GET_INFO = _ioc(2, SOF_CDEV_IOC_MAGIC, 0x01, 716)
SOF_IOC_PM_CTL = _ioc(3, SOF_CDEV_IOC_MAGIC, 0x02, 32)
SOF_IOC_IPC_LARGE_CFG = _ioc(3, SOF_CDEV_IOC_MAGIC, 0x11, 32)
SOF_IOC_WIN_READ = _ioc(3, SOF_CDEV_IOC_MAGIC, 0x21, 32)


def _read_text_file(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read().strip().rstrip("\x00")
    except OSError:
        return ""


def _read_bin_file(path: str, max_bytes: int = 16384) -> Tuple[Optional[bytes], int]:
    """Read binary file read-only; returns (data, errno_on_error)."""
    try:
        with open(path, "rb") as f:
            return f.read(max_bytes), 0
    except OSError as e:
        return None, (e.errno or 5)


def _discover_debugfs_sof() -> Tuple[Optional[str], bool]:
    """Locate /sys/kernel/debug/sof or /d/sof; returns (path, permission_denied)."""
    perm_denied = False
    for candidate in ("/sys/kernel/debug/sof", "/d/sof"):
        try:
            if os.path.isdir(candidate):
                os.listdir(candidate)
                return candidate, False
        except PermissionError:
            perm_denied = True
            return candidate, True
        except OSError:
            pass
    # Also check parent debugfs root permission if /sys/kernel/debug itself is 0700
    for parent in ("/sys/kernel/debug", "/d"):
        try:
            if os.path.ismount(parent) or os.path.isdir(parent):
                os.listdir(parent)
        except PermissionError:
            perm_denied = True
        except OSError:
            pass
    return None, perm_denied


def _read_pci_id(dev_path: str, attr: str) -> int:
    """Read a PCI sysfs ID attribute such as 'vendor' / 'device' (0 on error)."""
    try:
        with open(os.path.join(dev_path, attr), "r", encoding="ascii") as f:
            return int(f.read().strip(), 16)
    except (OSError, ValueError):
        return 0


def _discover_sof_pci_and_card() -> dict:
    """Read-only SysFS discovery of local SOF PCI/platform device & ALSA sound card."""
    info = {
        "bdf": "",
        "pci_path": "",
        "driver": "",
        "card_index": -1,
        "card_dev_path": "",
        "pci_vendor": 0,
        "pci_device": 0,
        "hw_ip_version": 4,
        "num_cores": 4,
        "platform": "",
        "fw_filename": "",
    }
    pci_dir = "/sys/bus/pci/devices"
    if os.path.isdir(pci_dir):
        try:
            bdfs = sorted(os.listdir(pci_dir))
        except OSError:
            bdfs = []
        for bdf in bdfs:
            dev_path = os.path.join(pci_dir, bdf)
            drv_link = os.path.join(dev_path, "driver")
            try:
                drv_target = os.readlink(drv_link)
            except OSError:
                continue
            drv = os.path.basename(drv_target)
            if not (drv.startswith("sof-audio-pci") or "sof" in drv):
                continue
            info["bdf"] = bdf
            info["pci_path"] = dev_path
            info["driver"] = drv
            info["pci_vendor"] = _read_pci_id(dev_path, "vendor")
            info["pci_device"] = _read_pci_id(dev_path, "device")
            if "ptl" in drv or "wcl" in drv or "nvl" in drv:
                info["hw_ip_version"] = 6
                info["num_cores"] = 5
            elif "lnl" in drv:
                info["hw_ip_version"] = 5
                info["num_cores"] = 5
            elif "mtl" in drv or "arl" in drv:
                info["hw_ip_version"] = 4
                info["num_cores"] = 4
            else:
                info["hw_ip_version"] = 2
                info["num_cores"] = 4
            if drv.startswith("sof-audio-pci-intel-"):
                short = drv[len("sof-audio-pci-intel-") :]
                info["platform"] = f"sof-{short} ({bdf})"
                info["fw_filename"] = f"sof-{short}.ri"
            else:
                info["platform"] = f"{drv} ({bdf})"
                info["fw_filename"] = "sof.ri"
            snd_dir = os.path.join(dev_path, "sound")
            if os.path.isdir(snd_dir):
                try:
                    pci_cards = []
                    for entry in os.listdir(snd_dir):
                        m = re.match(r"^card(\d+)$", entry)
                        if m:
                            pci_cards.append((int(m.group(1)), entry))
                    for card_num, entry in sorted(pci_cards):
                        card_dev = os.path.join(snd_dir, entry, "device")
                        try:
                            c_res = os.path.realpath(card_dev)
                            if "probes" in c_res.lower():
                                continue
                        except OSError:
                            pass
                        info["card_index"] = card_num
                        info["card_dev_path"] = dev_path
                        break
                except OSError:
                    pass
            break

    # Check /sys/class/sound/card* if card index not resolved yet (e.g. non-PCI SOF)
    if info["card_index"] < 0 and os.path.isdir("/sys/class/sound"):
        try:
            card_entries = []
            for entry in os.listdir("/sys/class/sound"):
                m = re.match(r"^card(\d+)$", entry)
                if m:
                    card_entries.append((int(m.group(1)), entry))
            card_entries.sort()
        except OSError:
            card_entries = []
        for card_num, entry in card_entries:
            dev_link = os.path.join("/sys/class/sound", entry, "device")
            try:
                resolved = os.path.realpath(dev_link)
                drv = os.path.basename(os.readlink(os.path.join(resolved, "driver")))
            except OSError:
                continue
            if "probes" in resolved.lower() or "probes" in drv.lower():
                continue
            is_sof_drv = (
                drv.startswith("sof-audio")
                or drv.startswith("snd_sof")
                or drv.startswith("sof-")
            )
            if (info["bdf"] and info["bdf"] in resolved) or is_sof_drv:
                info["card_index"] = card_num
                info["card_dev_path"] = resolved
                if not info["driver"]:
                    info["driver"] = drv
                break

    # Fallback: check /proc/asound/cards specifically for an ALSA driver starting with "sof"
    if info["card_index"] < 0:
        cards_txt = _read_text_file("/proc/asound/cards")
        for line in cards_txt.splitlines():
            if "probes" in line.lower():
                continue
            m = re.match(r"^\s*(\d+)\s+\[[^\]]*\]:\s*(sof(?:-[^\s]+)?)\b", line)
            if m:
                info["card_index"] = int(m.group(1))
                if not info["platform"]:
                    info["platform"] = line.split(":", 1)[-1].strip()[:31]
                break

    return info


def probe_local_sof_device(cdev_path: str = "/dev/sof-dsp0") -> dict:
    """
    Check read-only whether a local SOF device is present on this host.
    Returns status dictionary suitable for CLI diagnostics and UI grey-out logic.
    """
    hw = _discover_sof_pci_and_card()
    dbg_root, dbg_perm_denied = _discover_debugfs_sof()
    cdev_disp = cdev_path or "/dev/sof-dsp0"
    has_cdev = os.path.exists(cdev_path) if cdev_path else False
    cdev_accessible = bool(has_cdev and os.access(cdev_path, os.R_OK | os.W_OK))
    cdev_perm_denied = bool(has_cdev and not cdev_accessible)
    has_pci_or_card = bool(hw["bdf"] or hw["driver"] or hw["card_index"] >= 0)
    has_debugfs = dbg_root is not None

    # Local device counts as available only if SOF hardware/driver/debugfs/cdev exists
    available = has_pci_or_card or has_debugfs or has_cdev

    dbg_warning = ""
    if dbg_perm_denied:
        dbg_warning = "SOF DebugFS permission denied (run with sudo for full telemetry)"
    elif not has_debugfs:
        dbg_warning = "SOF DebugFS (/sys/kernel/debug/sof) not present/mounted"

    cdev_warning = ""
    if not has_cdev:
        cdev_warning = f"{cdev_disp} not present (PM wake/hold-d0 and IOCTL stats unavailable)"
    elif cdev_perm_denied:
        cdev_warning = f"{cdev_disp} permission denied (need rw access for PM wake/hold-d0 and IOCTL stats)"

    mode = "none"
    reason = ""
    warning = ""
    if not available:
        if dbg_perm_denied:
            reason = (
                f"SOF DebugFS permission denied (run with sudo), and no SOF PCI/ALSA device or "
                f"{cdev_disp} found"
            )
        else:
            reason = (
                f"No local SOF kernel devices found (no SOF PCI/ALSA/DebugFS or {cdev_disp})"
            )
        warning = reason
    elif has_debugfs and not dbg_perm_denied:
        mode = "debugfs"
        reason = f"Local DebugFS ({dbg_root})" + (f" + SysFS ({hw['bdf']})" if hw["bdf"] else "")
        warning = cdev_warning
    elif has_pci_or_card:
        mode = "sysfs"
        notes = [n for n in (dbg_warning, cdev_warning) if n]
        warning = "; ".join(notes)
        reason = f"Local SysFS ({hw['bdf'] or hw['platform']})" + (f"; {warning}" if warning else "")
    elif has_cdev:
        mode = "cdev"
        if cdev_perm_denied:
            notes = [n for n in (cdev_warning, "no SOF PCI/ALSA/DebugFS found") if n]
            warning = "; ".join(notes)
            reason = f"Local CDEV ({cdev_disp}; {cdev_warning})"
        else:
            notes = [n for n in ("SOF PCI/ALSA SysFS not present", dbg_warning) if n]
            warning = "; ".join(notes)
            reason = f"Local CDEV ({cdev_disp})"

    return {
        "available": available,
        "mode": mode,
        "has_pci": bool(hw["bdf"]),
        "has_card": hw["card_index"] >= 0,
        "has_debugfs": has_debugfs,
        "debugfs_perm_denied": dbg_perm_denied,
        "cdev_path": cdev_disp,
        "has_cdev": has_cdev,
        "cdev_accessible": cdev_accessible,
        "cdev_perm_denied": cdev_perm_denied,
        "debugfs_root": dbg_root or "",
        "bdf": hw["bdf"],
        "driver": hw["driver"],
        "platform": hw["platform"],
        "card_index": hw["card_index"],
        "reason": reason,
        "warning": warning,
    }


class _LocalSysfsDebugfsReader:
    """Strictly read-only local host reader via SOF DebugFS, SysFS, ProcFS, and FW .ri manifest."""

    def __init__(self, debugfs_override: str = ""):
        self.debugfs_override = debugfs_override
        self.hw: dict = {}
        self.debugfs_root: Optional[str] = None
        self.debugfs_perm_denied: bool = False
        self.cached_fw_mods_tlv: bytes = b""
        self.fw_mods_scanned: bool = False
        self.last_note: str = ""

    def discover(self) -> bool:
        self.hw = _discover_sof_pci_and_card()
        if self.debugfs_override and os.path.isdir(self.debugfs_override):
            try:
                os.listdir(self.debugfs_override)
                self.debugfs_root = self.debugfs_override
                self.debugfs_perm_denied = False
            except PermissionError:
                self.debugfs_root = self.debugfs_override
                self.debugfs_perm_denied = True
        else:
            self.debugfs_root, self.debugfs_perm_denied = _discover_debugfs_sof()

        has_hw = bool(self.hw["bdf"] or self.hw["driver"] or self.hw["card_index"] >= 0)
        return has_hw or (self.debugfs_root is not None)

    def _dbg(self, rel: str) -> str:
        if not self.debugfs_root:
            return ""
        return os.path.join(self.debugfs_root, rel)

    def _read_pm_active(self) -> Optional[bool]:
        for base in (self.hw.get("pci_path", ""), self.hw.get("card_dev_path", "")):
            if not base:
                continue
            st = _read_text_file(os.path.join(base, "power", "runtime_status"))
            if st == "active":
                return True
            if st in ("suspended", "suspending", "resuming"):
                return False
        return None

    def _count_running_alsa(self) -> int:
        card_idx = self.hw.get("card_index", -1)
        if card_idx < 0:
            return 0
        card_dir = f"/proc/asound/card{card_idx}"
        if not os.path.isdir(card_dir):
            return 0
        running = 0
        try:
            for pcm in os.listdir(card_dir):
                if not pcm.startswith("pcm"):
                    continue
                pcm_dir = os.path.join(card_dir, pcm)
                if not os.path.isdir(pcm_dir):
                    continue
                for sub in os.listdir(pcm_dir):
                    if not sub.startswith("sub"):
                        continue
                    st_txt = _read_text_file(os.path.join(pcm_dir, sub, "status"))
                    if "RUNNING" in st_txt:
                        running += 1
        except OSError:
            pass
        return running

    def _read_fw_state(self) -> int:
        p = self._dbg("fw_state")
        if not p:
            return 0
        data, err = _read_bin_file(p, 64)
        if err == 13:
            self.debugfs_perm_denied = True
        if not data:
            return 0
        if len(data) == 4:
            (val,) = struct.unpack_from("<I", data, 0)
            if val <= 16:
                return val
        txt = data.decode("ascii", errors="ignore").strip().rstrip("\x00")
        if txt.isdigit():
            val = int(txt)
            if val <= 16:
                return val
        if len(data) >= 4:
            (val,) = struct.unpack_from("<I", data, 0)
            if val <= 16:
                return val
        return 0

    def _read_fw_version(self) -> Tuple[int, int, int, int]:
        p = self._dbg("fw_version")
        if not p:
            return 0, 0, 0, 0
        data, err = _read_bin_file(p, 256)
        if err == 13:
            self.debugfs_perm_denied = True
        if not data:
            return 0, 0, 0, 0
        # 1. Text format fallback ("v2.11.0-1" or "version: 2.11.0.1")
        if all(32 <= b < 127 or b in (9, 10, 13, 0) for b in data[: min(len(data), 48)]):
            txt = data.decode("ascii", errors="ignore")
            m = re.search(r"(\d+)\.(\d+)\.(\d+)(?:[.\-](\d+))?", txt)
            if m:
                return (
                    int(m.group(1)) & 0xFFFF,
                    int(m.group(2)) & 0xFFFF,
                    int(m.group(3)) & 0xFFFF,
                    int(m.group(4) or 0) & 0xFFFF,
                )
        # 2. Mainline binary struct sof_ipc_fw_version (4B sof_ipc_hdr + HHHH major/minor/micro/build)
        if len(data) >= 12:
            _, maj, min_v, mic, bld = struct.unpack_from("<IHHHH", data, 0)
            if maj < 1000 and min_v < 1000:
                return maj, min_v, mic, bld
        return 0, 0, 0, 0

    def _read_modules_from_fw_ri(self, fw_path: str, fw_name: str) -> bytes:
        if self.fw_mods_scanned:
            return self.cached_fw_mods_tlv
        self.fw_mods_scanned = True

        candidates = []
        if fw_path and fw_name:
            candidates.append(f"/lib/firmware/{fw_path}/{fw_name}")
            candidates.append(f"/vendor/firmware/{fw_path}/{fw_name}")
        if fw_name:
            candidates.append(f"/lib/firmware/{fw_name}")

        fw_blob = b""
        for cand in candidates:
            if os.path.isfile(cand):
                try:
                    with open(cand, "rb") as f:
                        fw_blob = f.read(16 * 1024 * 1024)
                    if fw_blob:
                        break
                except OSError:
                    pass

        if not fw_blob:
            return b""

        tlv = extract_fw_modules_tlv(fw_blob, max_tlv_bytes=4096)
        if tlv:
            self.cached_fw_mods_tlv = tlv
        return self.cached_fw_mods_tlv

    def poll_raw_snapshot(self, parser: TelemetryParser) -> Optional[bytes]:
        if not self.hw and not self.debugfs_root:
            if not self.discover():
                return None

        fw_path = _read_text_file(self._dbg("fw_profile/fw_path")) if self.debugfs_root else ""
        fw_name = _read_text_file(self._dbg("fw_profile/fw_name")) if self.debugfs_root else ""
        ipc_txt = _read_text_file(self._dbg("fw_profile/ipc_type")) if self.debugfs_root else ""
        ipc_type = int(ipc_txt) if ipc_txt.isdigit() else 1

        fw_state = self._read_fw_state()
        ver_maj, ver_min, ver_mic, ver_bld = self._read_fw_version()

        pm_active_sys = self._read_pm_active()
        if pm_active_sys is None:
            pm_active = (fw_state == 7)
        else:
            pm_active = pm_active_sys
        dsp_pwr_state = 1 if pm_active else 4

        platform = self.hw.get("platform") or ""
        if not platform and fw_name:
            platform = f"{os.path.splitext(fw_name)[0]} (local)"
        elif not platform and self.hw.get("driver"):
            # Non-PCI discovery: keep the driver name so the name-based clock lookup works
            platform = f"{self.hw['driver']} (local)"
        elif not platform:
            platform = "local-sof"
        # Same wire format sof_remote_server uses: PCI ID marker in the platform string
        platform = dsp_clocks.append_platform_did(
            platform, self.hw.get("pci_vendor", 0), self.hw.get("pci_device", 0)
        )
        fw_filename = fw_name or self.hw.get("fw_filename") or "sof.ri"
        num_cores = self.hw.get("num_cores", 4)
        hw_ip = self.hw.get("hw_ip_version", 4)
        active_pcm = self._count_running_alsa()

        flags_present = 0
        fw_regs = b"\x00" * 512
        tel2_slot = b"\x00" * 4096
        telem_slot_b = b"\x00" * 512

        notes = []
        if self.debugfs_perm_denied:
            notes.append("DebugFS permission denied (run with sudo for full telemetry)")

        # Only read D0-only debugfs files when DSP is active (or PM status unavailable)
        if self.debugfs_root and not self.debugfs_perm_denied and (pm_active_sys is not False):
            # 1. Window 0 fw_regs
            r_data, r_err = _read_bin_file(self._dbg("fw_regs"), 512)
            if r_data and len(r_data) >= 20:
                if struct.unpack_from("<I", r_data, 0)[0] != 0xFFFFFFFF:
                    fw_regs = r_data[:512].ljust(512, b"\x00")
                    flags_present |= SOF_TELEM_FL_FW_REGS
            elif r_err == 13:
                notes.append("fw_regs permission denied")

            # 2. MW2 Slot 1 TEL2 (/sys/kernel/debug/sof/exception) - only valid once BOOT_COMPLETE
            exc_data, exc_err = (
                _read_bin_file(self._dbg("exception"), 4096)
                if fw_state == 7
                else (None, 0)
            )
            if exc_data and len(exc_data) >= 256:
                bias = sof_tel2_slot_bias(exc_data)
                first_u32 = struct.unpack_from("<I", exc_data, 0)[0]
                if bias == 4 or (len(exc_data) <= 4092 and first_u32 not in (0x0000C0DE, 0xDEC0AD0B)):
                    norm = bytearray(4096)
                    struct.pack_into("<I", norm, 0, 0x0000C0DE)
                    copy_len = min(len(exc_data), 4092)
                    norm[4 : 4 + copy_len] = exc_data[:copy_len]
                    tel2_slot = bytes(norm)
                else:
                    tel2_slot = exc_data[:4096].ljust(4096, b"\x00")

                if sof_tel2_slot_bias(tel2_slot) >= 0 or first_u32 != 0xFFFFFFFF:
                    flags_present |= SOF_TELEM_FL_TELEM_SLOT | SOF_TELEM_FL_TEL2_SLOT
                    telem_slot = bytearray(512)
                    if sof_tel2_slot_bias(tel2_slot) == 0:
                        telem_slot[:4] = tel2_slot[:4]
                        for c in range(5):
                            telem_slot[4 + c * 32 : 4 + (c + 1) * 32] = tel2_slot[
                                4 + c * 40 : 4 + c * 40 + 32
                            ]
                    else:
                        telem_slot[:] = tel2_slot[:512]
                    telem_slot_b = bytes(telem_slot)
            elif exc_err == 13:
                notes.append("exception permission denied")

        enabled_cores_mask = 1 if pm_active else 0
        if flags_present & SOF_TELEM_FL_TELEM_SLOT:
            for c in range(min(5, num_cores)):
                (t_cnt,) = struct.unpack_from("<I", telem_slot_b, 4 + c * 32)
                (avg_u,) = struct.unpack_from("<I", telem_slot_b, 4 + c * 32 + 16)
                if t_cnt not in (0, 0xFFFFFFFF) or avg_u not in (0, 0xFFFFFFFF):
                    enabled_cores_mask |= 1 << c

        # 3. Synthesize module names from firmware .ri manifest (read-only)
        mod_info_tlv = self._read_modules_from_fw_ri(fw_path, fw_name)
        if mod_info_tlv:
            flags_present |= SOF_TELEM_FL_MODULES_INFO_TLV

        self.last_note = "; ".join(notes)

        # Build 716-byte sof_cdev_info header matching parse_cdev_info_into
        info_hdr = struct.pack(
            "<IIIIIIIIHHHHI32s64s",
            SOF_CDEV_ABI_VERSION,
            ipc_type,
            fw_state,
            dsp_pwr_state,
            1 if pm_active else 0,
            num_cores,
            enabled_cores_mask,
            4096,
            ver_maj,
            ver_min,
            ver_mic,
            ver_bld,
            hw_ip,
            platform.encode("ascii", errors="replace")[:31],
            fw_filename.encode("ascii", errors="replace")[:63],
        )
        info_buf = info_hdr.ljust(716, b"\x00")

        return (
            info_buf
            + struct.pack("<II", flags_present, active_pcm)
            + fw_regs
            + telem_slot_b
            + (b"\x00" * 4096)
            + struct.pack("<I", 0)
            + (b"\x00" * 2048)
            + struct.pack("<I", 0)
            + (b"\x00" * 256)
            + struct.pack("<I", 0)
            + (b"\x00" * 4096)
            + struct.pack("<I", len(mod_info_tlv))
            + mod_info_tlv[:4096].ljust(4096, b"\x00")
            + struct.pack("<I", len(tel2_slot) if (flags_present & SOF_TELEM_FL_TEL2_SLOT) else 0)
            + tel2_slot[:4096].ljust(4096, b"\x00")
            + struct.pack("<I", 0)
            + (b"\x00" * 8192)
        )


class LocalCdevBackend(RemoteTcpBackend):
    """Direct local host backend (read-only DebugFS/SysFS by default, or explicit /dev/sof-dsp* cdev)."""

    def __init__(self, cdev_path: str = "auto", port: int = SOF_NET_DEFAULT_PORT):
        super().__init__("127.0.0.1", port)
        self.cdev_path = cdev_path or "auto"
        self.cdev_fd: int = -1
        self.mode: str = "none"
        self.is_read_only: bool = True
        self.transport_label: str = "Local DebugFS/SysFS (Read-Only)"
        self.last_error: str = ""
        self.last_note: str = ""
        self._connect_note: str = ""
        self._sys_reader: Optional[_LocalSysfsDebugfsReader] = None

    def connect(self) -> bool:
        self.close()
        self.last_error = ""
        self.last_note = ""
        self._connect_note = ""
        spec = self.cdev_path

        # Explicit character device path (e.g. /dev/sof-dsp0)
        if spec.startswith("/dev/"):
            probe = probe_local_sof_device(spec)
            try:
                self.cdev_fd = os.open(spec, os.O_RDWR)
                self.mode = "cdev"
                self.is_read_only = False
                self.transport_label = f"Local CDEV ({spec})"
                notes = []
                if not probe["has_pci"] and not probe["has_card"]:
                    notes.append("SOF PCI/ALSA SysFS not present")
                if probe["debugfs_perm_denied"]:
                    notes.append("SOF DebugFS permission denied (run with sudo for full telemetry)")
                elif not probe["has_debugfs"]:
                    notes.append("SOF DebugFS (/sys/kernel/debug/sof) not present/mounted")
                self._connect_note = "; ".join(notes)
                self.last_note = self._connect_note
                return True
            except OSError as e:
                self.cdev_fd = -1
                if probe["has_debugfs"] or probe["has_pci"] or probe["has_card"]:
                    self.last_error = (
                        f"Cannot open {spec}: {e.strerror or e} "
                        f"(SysFS/DebugFS present; use --local auto for read-only mode)"
                    )
                else:
                    self.last_error = f"Cannot open {spec}: {e.strerror or e}"
                return False

        # Read-only DebugFS + SysFS + ProcFS mode (default for 'auto', 'debugfs', 'sysfs', or debugfs dir)
        dbg_override = spec if spec.startswith("/") else ""
        reader = _LocalSysfsDebugfsReader(debugfs_override=dbg_override)
        probe = probe_local_sof_device()
        if reader.discover():
            self._sys_reader = reader
            self.mode = "debugfs"
            self.is_read_only = True
            if reader.debugfs_root and not reader.debugfs_perm_denied:
                self.transport_label = f"Local DebugFS/SysFS ({reader.debugfs_root}, RO)"
            else:
                self.transport_label = "Local SysFS (RO)"

            notes = []
            if reader.debugfs_perm_denied:
                notes.append("SOF DebugFS permission denied (run with sudo for full telemetry)")
            elif not reader.debugfs_root:
                notes.append("SOF DebugFS (/sys/kernel/debug/sof) not present/mounted")
            if spec in ("auto", "sysfs", "debugfs"):
                if not probe.get("has_cdev"):
                    notes.append(
                        f"{probe.get('cdev_path', '/dev/sof-dsp0')} not present "
                        f"(PM wake/hold-d0 and IOCTL stats unavailable)"
                    )
                elif probe.get("cdev_perm_denied"):
                    notes.append(
                        f"{probe.get('cdev_path', '/dev/sof-dsp0')} permission denied "
                        f"(need rw access for PM wake/hold-d0 and IOCTL stats)"
                    )
            self._connect_note = "; ".join(notes)
            self.last_note = self._connect_note
            return True

        # In auto mode, fall back to /dev/sof-dsp0 when neither DebugFS nor SysFS is available
        cdev_default = probe.get("cdev_path", "/dev/sof-dsp0")
        if spec == "auto" and probe.get("has_cdev"):
            try:
                self.cdev_fd = os.open(cdev_default, os.O_RDWR)
                self.mode = "cdev"
                self.is_read_only = False
                self.transport_label = f"Local CDEV ({cdev_default})"
                self._connect_note = (
                    probe.get("warning") or "SOF SysFS/DebugFS not present; using Local CDEV"
                )
                self.last_note = self._connect_note
                return True
            except OSError as e:
                self.cdev_fd = -1
                self.last_error = (
                    f"No SOF SysFS/DebugFS found and cannot open {cdev_default}: {e.strerror or e}"
                )
                return False

        if spec != "auto" and probe.get("has_cdev"):
            target_desc = (
                f"DebugFS path '{spec}'"
                if spec.startswith("/")
                else f"SysFS/DebugFS mode '{spec}'"
            )
            self.last_error = (
                f"SOF {target_desc} unavailable (no SOF PCI/ALSA/DebugFS found); "
                f"{cdev_default} is present — pass --local {cdev_default} or --local auto"
            )
        else:
            self.last_error = probe.get("reason") or "No local SOF kernel devices found"
        return False

    def close(self):
        if self.cdev_fd >= 0:
            try:
                os.close(self.cdev_fd)
            except OSError:
                pass
            self.cdev_fd = -1
        self._sys_reader = None
        super().close()

    def _ioctl_win_read(
        self,
        win_id: int,
        offset: int,
        size: int,
        flags: int = 0,
        slot_type: int = 0,
        slot_index: int = 0,
    ) -> Optional[bytes]:
        if self.cdev_fd < 0:
            return None
        buf = (ctypes.c_uint8 * size)()
        wio = bytearray(
            struct.pack(
                "<IIIIIIQ",
                win_id,
                slot_type,
                slot_index,
                offset,
                size,
                flags,
                ctypes.addressof(buf),
            )
        )
        try:
            fcntl.ioctl(self.cdev_fd, SOF_IOC_WIN_READ, wio, True)
            return bytes(buf)
        except OSError:
            return None

    def _ioctl_large_cfg_get(self, param_id: int, cap: int) -> Optional[bytes]:
        if self.cdev_fd < 0:
            return None
        buf = (ctypes.c_uint8 * cap)()
        cfg = bytearray(
            struct.pack("<IIIIIIQ", 0, 0, param_id, 0, cap, 0, ctypes.addressof(buf))
        )
        try:
            fcntl.ioctl(self.cdev_fd, SOF_IOC_IPC_LARGE_CFG, cfg, True)
            _, _, _, _, out_len, _, _ = struct.unpack("<IIIIIIQ", cfg)
            return bytes(buf)[: min(cap, out_len)]
        except OSError:
            return None

    def pm_control(self, op: int, core_id: int = 0) -> Tuple[int, dict]:
        if self._sys_reader is not None and self.cdev_fd < 0:
            pm_active = self._sys_reader._read_pm_active()
            fw_st = self._sys_reader._read_fw_state()
            info = {
                "fw_state": fw_st,
                "dsp_power_state": 1 if pm_active else 4,
                "pm_runtime_active": bool(pm_active),
                "enabled_cores_mask": 1 if pm_active else 0,
                "fd_holding_d0": False,
                "read_only": True,
            }
            if op == SOF_PM_OP_QUERY:
                return 0, info
            return -95, info  # -EOPNOTSUPP in read-only local mode
        if self.cdev_fd < 0 and not self.connect():
            return -19, {}
        ctl = bytearray(struct.pack("<IIIIIIII", op, core_id, 0, 0, 0, 0, 0, 0))
        try:
            fcntl.ioctl(self.cdev_fd, SOF_IOC_PM_CTL, ctl, True)
            _, _, fw_st, pwr_st, pm_act, cmask, hold, _ = struct.unpack("<IIIIIIII", ctl)
            return 0, {
                "fw_state": fw_st,
                "dsp_power_state": pwr_st,
                "pm_runtime_active": bool(pm_act),
                "enabled_cores_mask": cmask,
                "fd_holding_d0": bool(hold),
            }
        except OSError as e:
            return -(e.errno or 5), {}

    def set_perf_measurement_state(self, state_val: int) -> int:
        if self._sys_reader is not None and self.cdev_fd < 0:
            return -95  # Read-only mode; do not issue IPC writes
        if self.cdev_fd < 0 and not self.connect():
            return -19
        try:
            for val in ((0, state_val) if state_val == 2 else (state_val,)):
                val_buf = (ctypes.c_uint32 * 1)(val)
                cfg = bytearray(
                    struct.pack(
                        "<IIIIIIQ",
                        0,
                        0,
                        IPC4_PERF_MEASUREMENTS_STATE,
                        1,
                        4,
                        0,
                        ctypes.addressof(val_buf),
                    )
                )
                fcntl.ioctl(self.cdev_fd, SOF_IOC_IPC_LARGE_CFG, cfg, True)
            return 0
        except OSError as e:
            return -(e.errno or 5)

    def poll_telemetry(self, force_full: bool = False, wake_dsp: bool = False) -> TelemetrySnapshot:
        if self._sys_reader is None and self.cdev_fd < 0 and not self.connect():
            return TelemetrySnapshot(timestamp=time.time(), connected=False)

        if self._sys_reader is not None and self.cdev_fd < 0:
            raw_snap = self._sys_reader.poll_raw_snapshot(self.parser)
            if not raw_snap:
                self.last_error = self._sys_reader.last_note or "Local DebugFS/SysFS telemetry read failed"
                return TelemetrySnapshot(timestamp=time.time(), connected=False)
            poll_notes = [n for n in (self._connect_note, self._sys_reader.last_note) if n]
            self.last_note = "; ".join(poll_notes)
            self.last_error = ""
            self.poll_counter += 1
            return self.parser.parse_composite_snapshot(raw_snap, wire_len=len(raw_snap))

        temp_hold = False
        if wake_dsp:
            st_q, q_res = self.pm_control(SOF_PM_OP_QUERY)
            if st_q == 0 and not q_res.get("fd_holding_d0", False):
                st_w, _ = self.pm_control(SOF_PM_OP_WAKE_HOLD)
                if st_w == 0:
                    temp_hold = True

        try:
            info_buf = bytearray(716)
            try:
                fcntl.ioctl(self.cdev_fd, SOF_IOC_GET_INFO, info_buf, True)
            except OSError:
                return TelemetrySnapshot(timestamp=time.time(), connected=False)

            full_poll = force_full or (self.poll_counter % 10 == 0)
            self.poll_counter += 1
            wflags = 1 if wake_dsp else 0
            flags_present = 0

            fw_regs = self._ioctl_win_read(SOF_CDEV_WIN_FW_REGS, 0, 512, wflags)
            if fw_regs:
                flags_present |= SOF_TELEM_FL_FW_REGS
            else:
                fw_regs = b"\x00" * 512

            tel2_slot = self._ioctl_win_read(
                SOF_CDEV_WIN_BY_SLOT_TYPE,
                0,
                4096,
                wflags,
                SOF_CDEV_SLOT_TELEMETRY,
                0,
            )
            if not tel2_slot:
                tel2_slot = self._ioctl_win_read(SOF_CDEV_WIN_DEBUG, 4096, 4096, wflags)
            if tel2_slot:
                flags_present |= SOF_TELEM_FL_TELEM_SLOT | SOF_TELEM_FL_TEL2_SLOT
                telem_slot = bytearray(512)
                if sof_tel2_slot_bias(tel2_slot) == 0:
                    telem_slot[:4] = tel2_slot[:4]
                    for c in range(5):
                        telem_slot[4 + c * 32 : 4 + (c + 1) * 32] = tel2_slot[
                            4 + c * 40 : 4 + c * 40 + 32
                        ]
                else:
                    telem_slot[:] = tel2_slot[:512]
                telem_slot_b = bytes(telem_slot)
            else:
                tel2_slot = b"\x00" * 4096
                telem_slot_b = b"\x00" * 512

            pmw2_win3 = self._ioctl_win_read(SOF_CDEV_WIN_PERF, 0, 8192, wflags)
            if not pmw2_win3:
                w3_4k = self._ioctl_win_read(SOF_CDEV_WIN_PERF, 0, 4096, wflags)
                pmw2_win3 = (w3_4k + b"\x00" * 4096) if w3_4k else b""
            if pmw2_win3:
                flags_present |= SOF_TELEM_FL_PERF_WIN3 | SOF_TELEM_FL_PMW2_WIN3
                perf_win3 = pmw2_win3[:4096]
            else:
                pmw2_win3 = b"\x00" * 8192
                perf_win3 = b"\x00" * 4096

            mem_tlv = b""
            pwr_tlv = b""
            ext_perf_tlv = b""
            mod_info_tlv = b""
            if full_poll:
                m_b = self._ioctl_large_cfg_get(IPC4_MEMORY_STATE_INFO_GET, 2048)
                if m_b:
                    mem_tlv = m_b
                    flags_present |= SOF_TELEM_FL_MEM_STATE_TLV
                p_b = self._ioctl_large_cfg_get(IPC4_POWER_STATE_INFO_GET, 256)
                if p_b:
                    pwr_tlv = p_b
                    flags_present |= SOF_TELEM_FL_PWR_STATE_TLV
                e_b = self._ioctl_large_cfg_get(
                    IPC4_EXTENDED_GLOBAL_PERF_DATA, 4096
                ) or self._ioctl_large_cfg_get(IPC4_GLOBAL_PERF_DATA, 4096)
                if e_b:
                    ext_perf_tlv = e_b
                    flags_present |= SOF_TELEM_FL_EXT_PERF_TLV
                mi_b = self._ioctl_large_cfg_get(IPC4_MODULES_INFO_GET, 4096)
                if mi_b:
                    mod_info_tlv = mi_b
                    flags_present |= SOF_TELEM_FL_MODULES_INFO_TLV

            raw_snap = (
                bytes(info_buf)
                + struct.pack("<II", flags_present, 0)
                + fw_regs[:512].ljust(512, b"\x00")
                + telem_slot_b[:512].ljust(512, b"\x00")
                + perf_win3[:4096].ljust(4096, b"\x00")
                + struct.pack("<I", len(mem_tlv))
                + mem_tlv[:2048].ljust(2048, b"\x00")
                + struct.pack("<I", len(pwr_tlv))
                + pwr_tlv[:256].ljust(256, b"\x00")
                + struct.pack("<I", len(ext_perf_tlv))
                + ext_perf_tlv[:4096].ljust(4096, b"\x00")
                + struct.pack("<I", len(mod_info_tlv))
                + mod_info_tlv[:4096].ljust(4096, b"\x00")
                + struct.pack("<I", len(tel2_slot))
                + tel2_slot[:4096].ljust(4096, b"\x00")
                + struct.pack("<I", len(pmw2_win3))
                + pmw2_win3[:8192].ljust(8192, b"\x00")
            )
            self.last_note = self._connect_note
            self.last_error = ""
            return self.parser.parse_composite_snapshot(raw_snap, wire_len=len(raw_snap))
        finally:
            if temp_hold:
                self.pm_control(SOF_PM_OP_RELEASE_HOLD)

    def _read_fs_profile_paths(self) -> Tuple[str, str, str]:
        dbg_root = (
            self._sys_reader.debugfs_root
            if self._sys_reader is not None and self._sys_reader.debugfs_root
            else None
        )
        if not dbg_root:
            dbg_root, _ = _discover_debugfs_sof()
        if not dbg_root:
            return "", "", ""
        fw_path = _read_text_file(os.path.join(dbg_root, "fw_profile/fw_path"))
        fw_name = _read_text_file(os.path.join(dbg_root, "fw_profile/fw_name"))
        lib_path = _read_text_file(os.path.join(dbg_root, "fw_profile/fw_lib_path"))
        return fw_path, fw_name, lib_path

    def query_running_fw_version(self) -> str:
        """Return currently loaded/running SOF firmware version on local device."""
        if self.cdev_fd >= 0:
            info_buf = bytearray(716)
            try:
                fcntl.ioctl(self.cdev_fd, SOF_IOC_GET_INFO, info_buf, True)
                maj, min_v, mic, bld = struct.unpack_from("<HHHH", info_buf, 32)
                if (maj, min_v, mic, bld) != (0, 0, 0, 0):
                    return f"{maj}.{min_v}.{mic}.{bld}"
            except OSError:
                pass
        if self._sys_reader is not None:
            maj, min_v, mic, bld = self._sys_reader._read_fw_version()
            if (maj, min_v, mic, bld) != (0, 0, 0, 0):
                return f"{maj}.{min_v}.{mic}.{bld}"
        dbg_root, _ = _discover_debugfs_sof()
        if dbg_root:
            r = _LocalSysfsDebugfsReader(debugfs_override=dbg_root)
            r.debugfs_root = dbg_root
            maj, min_v, mic, bld = r._read_fw_version()
            if (maj, min_v, mic, bld) != (0, 0, 0, 0):
                return f"{maj}.{min_v}.{mic}.{bld}"
        return ""

    def query_dsp_modules(self, wake_dsp: bool = False) -> Dict[str, Any]:
        """Query local DSP-resident libraries and modules via /dev/sof-dsp0 ioctl."""
        if self._sys_reader is not None and self.cdev_fd < 0:
            return {
                "dsp_available": False,
                "dsp_status": "read-only mode (DebugFS/SysFS cannot send IPC4_MODULES_INFO_GET; pass /dev/sof-dsp0 or --host)",
                "libraries": [],
                "modules": [],
            }
        if self.cdev_fd < 0 and not self.connect():
            return {
                "dsp_available": False,
                "dsp_status": self.last_error or "local /dev/sof-dsp0 unavailable",
                "libraries": [],
                "modules": [],
            }
        temp_hold = False
        if wake_dsp:
            st_q, q_res = self.pm_control(SOF_PM_OP_QUERY)
            if st_q == 0 and not q_res.get("fd_holding_d0", False):
                st_w, _ = self.pm_control(SOF_PM_OP_WAKE_HOLD)
                if st_w == 0:
                    temp_hold = True
        try:
            libs_raw = self._ioctl_large_cfg_get(IPC4_LIBRARIES_INFO_GET, 4096)
            libs = parse_ipc4_libraries_info(libs_raw) if libs_raw else []
            mods_raw = self._ioctl_large_cfg_get(IPC4_MODULES_INFO_GET, 8192)
            if mods_raw:
                mods = parse_ipc4_modules_info(mods_raw, libs)
                return {
                    "dsp_available": True,
                    "dsp_status": f"live CDEV IPC4 query ({len(mods)} modules across {len(libs) or 1} libs)",
                    "libraries": libs,
                    "modules": mods,
                }
            st_q, q_res = self.pm_control(SOF_PM_OP_QUERY)
            if st_q == 0 and not q_res.get("pm_runtime_active", False):
                return {
                    "dsp_available": False,
                    "dsp_status": "DSP suspended (D3); pass --wake to query live DSP modules",
                    "libraries": libs,
                    "modules": [],
                }
            return {
                "dsp_available": False,
                "dsp_status": "IPC4_MODULES_INFO_GET failed on /dev/sof-dsp0",
                "libraries": libs,
                "modules": [],
            }
        finally:
            if temp_hold:
                self.pm_control(SOF_PM_OP_RELEASE_HOLD)

    def query_fs_modules(
        self,
        sof_version: str = "",
        extra_dirs: Sequence[str] = (),
        include_all_versions: bool = False,
    ) -> Dict[str, Any]:
        """Scan local host FS firmware and LLEXT files using DebugFS profile or --fw-dir."""
        fw_path, fw_name, lib_path = self._read_fs_profile_paths()
        inv = scan_fs_modules(
            fw_path=fw_path,
            fw_name=fw_name,
            lib_path=lib_path,
            extra_dirs=extra_dirs,
            sof_version=sof_version,
            include_all_versions=include_all_versions,
        )
        inv["supported"] = True
        return inv

    def query_module_inventory(
        self,
        scope: str = "all",
        sof_version: str = "",
        extra_dirs: Sequence[str] = (),
        wake_dsp: bool = False,
        include_all_versions: bool = False,
    ) -> Dict[str, Any]:
        """Gather and reconcile local FS and DSP-resident module inventory."""
        return gather_module_inventory(
            self,
            scope=scope,
            sof_version=sof_version,
            extra_dirs=extra_dirs,
            wake_dsp=wake_dsp,
            include_all_versions=include_all_versions,
        )


LocalHostBackend = LocalCdevBackend


def build_backend_for_target(target: str, default_port: int = SOF_NET_DEFAULT_PORT) -> RemoteTcpBackend:
    """Instantiate a LocalCdevBackend or RemoteTcpBackend from a CLI/UI target string."""
    t = (target or "").strip()
    if t == "local" or t.startswith("local:") or t.startswith("/"):
        if t == "local":
            dev_path = "auto"
        elif t.startswith("local:"):
            dev_path = t.split("local:", 1)[-1] or "auto"
        else:
            dev_path = t
        return LocalCdevBackend(dev_path, default_port)

    if ":" in t:
        host, port_s = t.rsplit(":", 1)
        port = int(port_s)
    else:
        host, port = t, default_port
    return RemoteTcpBackend(host, port)


def emit_new_backend_notes(
    backend: Any,
    seen_notes: Set[str],
    stream: Any = None,
) -> None:
    """Emit newly discovered non-fatal backend notices (e.g. polling permission warnings) once."""
    note_str = str(getattr(backend, "last_note", "") or "").strip()
    if not note_str:
        return
    new_parts: List[str] = []
    for part in (p.strip() for p in note_str.split(";")):
        if part and part not in seen_notes:
            seen_notes.add(part)
            new_parts.append(part)
    if new_parts:
        print(f"WARNING: {'; '.join(new_parts)}", file=(stream or sys.stderr))
