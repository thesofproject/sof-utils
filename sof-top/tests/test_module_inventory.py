# SPDX-License-Identifier: BSD-3-Clause
"""Unit tests for FS ($AM1/$AME, .llext ELF .mod_buildinfo) and DSP module inventory."""

import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import struct
import tempfile
import unittest
import uuid
from unittest import mock

TOP_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def _load_cli():
    path = os.path.join(TOP_DIR, "sof-top-cli")
    loader = importlib.machinery.SourceFileLoader("sof_top_cli_modinv_test", path)
    spec = importlib.util.spec_from_loader("sof_top_cli_modinv_test", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


import sys

if TOP_DIR not in sys.path:
    sys.path.insert(0, TOP_DIR)

import backend  # noqa: E402


def _pack_uuid(uuid_str: str) -> bytes:
    u = uuid.UUID(uuid_str)
    fields = u.fields
    tail = u.bytes[8:]
    return struct.pack("<IHH8B", fields[0], fields[1], fields[2], *tail)


def _pack_ame(
    name: str,
    uuid_str: str,
    type_bits: int = 0x20,  # domain_ll
    runtime_header: bytes = b"$AME",
    inst_max: int = 4,
    inst_bss: int = 256,
) -> bytes:
    ent = bytearray(116)
    ent[0:4] = runtime_header
    ent[4:12] = name.encode("ascii")[:8].ljust(8, b"\x00")
    ent[12:28] = _pack_uuid(uuid_str)
    struct.pack_into("<I", ent, 28, type_bits)
    struct.pack_into("<IHHIHH", ent, 64, 0x1000, 0, 0, 1, inst_max, inst_bss)
    return bytes(ent)


def _build_elf32_with_buildinfo(api_maj: int, api_mid: int, api_min: int) -> bytes:
    """Build minimal valid 32-bit little-endian ELF containing .mod_buildinfo."""
    shstrtab = b"\x00.shstrtab\x00.mod_buildinfo\x00"
    ver_word = ((api_maj & 0x3FF) << 20) | ((api_mid & 0x3FF) << 10) | (api_min & 0x3FF)
    buildinfo = struct.pack("<II", backend.SOF_MODULE_API_BUILD_INFO_FORMAT, ver_word)

    ehdr_sz = 52
    shstr_off = ehdr_sz
    bi_off = (shstr_off + len(shstrtab) + 3) & ~3
    shoff = (bi_off + len(buildinfo) + 3) & ~3

    ehdr = bytearray(ehdr_sz)
    ehdr[0:4] = b"\x7fELF"
    ehdr[4] = 1  # ELFCLASS32
    ehdr[5] = 1  # ELFDATA2LSB
    ehdr[6] = 1
    struct.pack_into("<HHIIIIIHHHHHH", ehdr, 16, 1, 94, 1, 0, 0, shoff, 0, ehdr_sz, 0, 0, 40, 3, 1)

    sh0 = struct.pack("<IIIIIIIIII", 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)
    sh1 = struct.pack("<IIIIIIIIII", 1, 3, 0, 0, shstr_off, len(shstrtab), 0, 0, 1, 0)
    sh2 = struct.pack("<IIIIIIIIII", 11, 1, 2, 0, bi_off, len(buildinfo), 0, 0, 4, 0)

    out = bytearray(shoff + 3 * 40)
    out[0:ehdr_sz] = ehdr
    out[shstr_off : shstr_off + len(shstrtab)] = shstrtab
    out[bi_off : bi_off + len(buildinfo)] = buildinfo
    out[shoff : shoff + 120] = sh0 + sh1 + sh2
    return bytes(out)


def _build_am1_image(
    version: tuple,
    modules: list,
    fw_flags: int = 0x2,
    header_name: str = "ADSPFW",
    trailer_elf: bytes = b"",
) -> bytes:
    maj, min_v, hot, bld = version
    hdr = struct.pack(
        "<4sI8sIII4H4I",
        b"$AM1",
        52,
        header_name.encode("ascii")[:8].ljust(8, b"\x00"),
        1,
        fw_flags,
        0,
        maj,
        min_v,
        hot,
        bld,
        len(modules),
        1,
        4096,
        0x2000,
    )
    prefix = b"\x00" * 64
    body = b"".join(modules)
    pad = b"\x00" * ((4 - (len(prefix) + len(hdr) + len(body)) % 4) % 4)
    return prefix + hdr + body + pad + trailer_elf


class ModuleInventoryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cli = _load_cli()

    def test_parse_ri_manifest_over_34_modules(self):
        mods = []
        for idx in range(42):
            uid = f"{idx + 1:08X}-1111-2222-3333-444455556666"
            mods.append(_pack_ame(f"MOD{idx:02d}", uid))
        blob = _build_am1_image((2, 15, 99, 1), mods, fw_flags=0x2)
        parsed = backend.parse_sof_manifest_image(blob, source_path="/tmp/sof-test.ri")
        self.assertTrue(parsed["found"])
        self.assertEqual(parsed["fw_version"], "2.15.99.1")
        self.assertEqual(parsed["num_modules"], 42)
        self.assertEqual(parsed["modules"][0]["name"], "MOD00")
        self.assertEqual(parsed["modules"][41]["name"], "MOD41")
        self.assertEqual(
            parsed["modules"][41]["uuid"],
            "0000002A-1111-2222-3333-444455556666",
        )

    def test_parse_llext_manifest_and_elf_buildinfo(self):
        u = "EACFACDC-2A87-C942-97E8-94C917A740DB"
        elf = _build_elf32_with_buildinfo(5, 0, 3)
        blob = _build_am1_image(
            (2, 15, 99, 1),
            [_pack_ame("WRTCNS2", u, type_bits=(1 << 0) | (1 << 5) | (1 << 17))],
            fw_flags=0x4,
            trailer_elf=elf,
        )
        parsed = backend.parse_sof_manifest_image(
            blob, source_path="/tmp/webrtc_ns2.llext", uuid_symlink=True
        )
        self.assertTrue(parsed["found"])
        self.assertTrue(parsed["is_library"])
        self.assertEqual(parsed["mod_api_version"], "5.0.3")
        self.assertEqual(len(parsed["modules"]), 1)
        m = parsed["modules"][0]
        self.assertEqual(m["name"], "WRTCNS2")
        self.assertEqual(m["uuid"], u)
        self.assertEqual(m["source"], "llext")
        self.assertTrue(m["user_mode"])
        self.assertTrue(m["uuid_symlink"])

    def test_scan_fs_modules_dedup_symlink_and_version_filter(self):
        with tempfile.TemporaryDirectory() as tmp:
            v15_dir = os.path.join(tmp, "v2.15")
            v16_dir = os.path.join(tmp, "v2.16")
            os.makedirs(v15_dir)
            os.makedirs(v16_dir)

            u_gain = "2B79E4F3-4675-F649-89DF-3BC194A91AEB"
            u_ns2 = "EACFACDC-2A87-C942-97E8-94C917A740DB"
            u_v16 = "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE"

            with open(os.path.join(v15_dir, "sof-test.ri"), "wb") as f:
                f.write(_build_am1_image((2, 15, 99, 1), [_pack_ame("GAIN", u_gain)]))

            llext_path = os.path.join(v15_dir, "webrtc_ns2.llext")
            with open(llext_path, "wb") as f:
                f.write(
                    _build_am1_image(
                        (2, 15, 99, 1),
                        [_pack_ame("WRTCNS2", u_ns2, type_bits=0x21)],
                        fw_flags=0x4,
                        trailer_elf=_build_elf32_with_buildinfo(5, 0, 3),
                    )
                )
            os.symlink("webrtc_ns2.llext", os.path.join(v15_dir, f"{u_ns2}.bin"))

            with open(os.path.join(v16_dir, "sof-next.ri"), "wb") as f:
                f.write(_build_am1_image((2, 16, 0, 0), [_pack_ame("NEXTMOD", u_v16)]))

            all_inv = backend.scan_fs_modules(extra_dirs=[tmp])
            self.assertEqual(all_inv["files_count"], 3)
            self.assertEqual(all_inv["available_versions"], ["2.15.99.1", "2.16.0.0"])
            names = {m["name"] for m in all_inv["modules"]}
            self.assertEqual(names, {"GAIN", "WRTCNS2", "NEXTMOD"})
            ns2 = next(m for m in all_inv["modules"] if m["name"] == "WRTCNS2")
            self.assertTrue(ns2["uuid_symlink"])

            filt_inv = backend.scan_fs_modules(extra_dirs=[tmp], sof_version="2.15")
            self.assertEqual({m["name"] for m in filt_inv["modules"]}, {"GAIN", "WRTCNS2"})
            self.assertEqual(filt_inv["available_versions"], ["2.15.99.1", "2.16.0.0"])

    def test_ipc4_libraries_and_modules_reconcile(self):
        u_gain = "2B79E4F3-4675-F649-89DF-3BC194A91AEB"
        u_ns2 = "EACFACDC-2A87-C942-97E8-94C917A740DB"
        u_dyn = "99999999-1111-2222-3333-444444444444"

        libs_raw = (
            struct.pack("<I", 2)
            + struct.pack("<I8sHHHHI", 0, b"ADSPFW\x00\x00", 2, 15, 99, 1, 1)
            + struct.pack("<I8sHHHHI", 1, b"WRTCNS2\x00", 2, 15, 99, 1, 1)
        )
        libs = backend.parse_ipc4_libraries_info(libs_raw)
        self.assertEqual(len(libs), 2)
        self.assertEqual(libs[1]["name"], "WRTCNS2")

        mods_raw = (
            struct.pack("<I", 2)
            + _pack_ame("GAIN", u_gain, runtime_header=struct.pack("<HH", 0x0001, 0))
            + _pack_ame(
                "DYNONLY",
                u_dyn,
                type_bits=0x21,
                runtime_header=struct.pack("<HH", (1 << 12) | 0, 2),
            )
        )
        dsp_mods = backend.parse_ipc4_modules_info(mods_raw, libs)
        self.assertEqual(len(dsp_mods), 2)
        self.assertEqual(dsp_mods[1]["lib_id"], 1)
        self.assertEqual(dsp_mods[1]["library_name"], "WRTCNS2")

        fs_inv = {
            "supported": True,
            "available_versions": ["2.15.99.1"],
            "files_count": 2,
            "modules": [
                {
                    "name": "GAIN",
                    "uuid": u_gain,
                    "source": "builtin",
                    "fw_version": "2.15.99.1",
                    "mod_api_version": "",
                    "uuid_symlink": False,
                    "domain": "LL",
                    "library_name": "sof-test.ri",
                    "fs_path": "/lib/firmware/sof-test.ri",
                },
                {
                    "name": "WRTCNS2",
                    "uuid": u_ns2,
                    "source": "llext",
                    "fw_version": "2.15.99.1",
                    "mod_api_version": "5.0.3",
                    "uuid_symlink": True,
                    "domain": "LL",
                    "library_name": "webrtc_ns2.llext",
                    "fs_path": "/lib/firmware/webrtc_ns2.llext",
                },
            ],
        }
        dsp_inv = {
            "dsp_available": True,
            "dsp_status": "live IPC4 query",
            "libraries": libs,
            "modules": dsp_mods,
        }
        rec = backend.reconcile_module_inventory(fs_inv, dsp_inv)
        self.assertEqual(rec["summary"]["resident_matched"], 1)
        self.assertEqual(rec["summary"]["fs_only"], 1)
        self.assertEqual(rec["summary"]["dsp_only"], 1)
        by_name = {r["name"]: r for r in rec["modules"]}
        self.assertEqual(by_name["GAIN"]["location"], "FS+DSP")
        self.assertEqual(by_name["GAIN"]["module_id"], 0x0001)
        self.assertEqual(by_name["WRTCNS2"]["location"], "FS-only")
        self.assertEqual(by_name["DYNONLY"]["location"], "DSP-only")
        self.assertEqual(by_name["DYNONLY"]["lib_id"], 1)

    def test_reconcile_prefers_matching_fw_version_on_duplicate_uuid(self):
        u_gain = "61BCA9A8-18D0-4A18-8E7B-2639219804B7"
        libs = [{"lib_id": 0, "name": "ADSPFW", "version": "2.15.99.1", "num_module_entries": 1}]
        dsp_mods = backend.parse_ipc4_modules_info(
            struct.pack("<I", 1) + _pack_ame("GAIN", u_gain, runtime_header=struct.pack("<HH", 0x0007, 0)),
            libs,
        )
        fs_inv = {
            "supported": True,
            "available_versions": ["2.14.1.1", "2.15.99.1"],
            "modules": [
                {"name": "GAIN", "uuid": u_gain, "source": "builtin", "fw_version": "2.14.1.1", "library_name": "old.ri"},
                {"name": "GAIN", "uuid": u_gain, "source": "builtin", "fw_version": "2.15.99.1", "library_name": "new.ri"},
            ],
        }
        rec = backend.reconcile_module_inventory(
            fs_inv,
            {"dsp_available": True, "dsp_status": "ok", "libraries": libs, "modules": dsp_mods},
        )
        by_ver = {r["fw_version"]: r["location"] for r in rec["modules"]}
        self.assertEqual(by_ver["2.15.99.1"], "FS+DSP")
        self.assertEqual(by_ver["2.14.1.1"], "FS-only")

    def test_cli_modules_fs_json_offline(self):
        with tempfile.TemporaryDirectory() as tmp:
            u_gain = "2B79E4F3-4675-F649-89DF-3BC194A91AEB"
            with open(os.path.join(tmp, "sof-test.ri"), "wb") as f:
                f.write(_build_am1_image((2, 15, 99, 1), [_pack_ame("GAIN", u_gain)]))

            out = io.StringIO()
            with (
                mock.patch.object(
                    self.cli,
                    "probe_local_sof_device",
                    return_value={"available": False, "reason": "No local SOF device"},
                ),
                contextlib.redirect_stdout(out),
            ):
                rc = self.cli.main(
                    ["--modules", "fs", "--fw-dir", tmp, "--format", "json"]
                )
            self.assertEqual(rc, 0)
            payload = json.loads(out.getvalue())
            self.assertEqual(payload["summary"]["fs_total"], 1)
            self.assertEqual(payload["modules"][0]["name"], "GAIN")
            self.assertEqual(payload["modules"][0]["location"], "FS-only")

    def test_gather_defaults_to_running_fw_and_target_device(self):
        class _FakeBackend:
            def __init__(self, dsp_ok: bool):
                self.dsp_ok = dsp_ok
                self.fs_calls = []

            def query_running_fw_version(self) -> str:
                return "2.15.99.1"

            def query_dsp_modules(self, wake_dsp: bool = False):
                if not self.dsp_ok:
                    return {
                        "dsp_available": False,
                        "dsp_status": "read-only mode",
                        "libraries": [],
                        "modules": [],
                    }
                u_gain = "61BCA9A8-18D0-4A18-8E7B-2639219804B7"
                libs = [{"lib_id": 0, "name": "ADSPFW", "version": "2.15.99.1", "num_module_entries": 1}]
                mods = backend.parse_ipc4_modules_info(
                    struct.pack("<I", 1) + _pack_ame("GAIN", u_gain, runtime_header=struct.pack("<HH", 7, 0)),
                    libs,
                )
                return {"dsp_available": True, "dsp_status": "ok", "libraries": libs, "modules": mods}

            def query_fs_modules(self, sof_version="", extra_dirs=(), include_all_versions=False):
                self.fs_calls.append((sof_version, tuple(extra_dirs), include_all_versions))
                u_gain = "61BCA9A8-18D0-4A18-8E7B-2639219804B7"
                all_mods = [
                    {"name": "GAIN", "uuid": u_gain, "source": "builtin", "fw_version": "2.14.1.1", "library_name": "old.ri"},
                    {"name": "GAIN", "uuid": u_gain, "source": "builtin", "fw_version": "2.15.99.1", "library_name": "new.ri"},
                ]
                kept = [m for m in all_mods if backend.match_fw_version_filter(m["fw_version"], sof_version)]
                return {
                    "supported": True,
                    "active_fw_path": "intel/sof-ipc4/arl-s",
                    "active_fw_name": "sof-arl-s.ri",
                    "active_lib_path": "intel/sof-ipc4-lib/arl-s",
                    "requested_version": sof_version,
                    "available_versions": ["2.14.1.1", "2.15.99.1"],
                    "files_count": 2,
                    "modules": kept,
                }

        be_live = _FakeBackend(dsp_ok=True)
        inv = backend.gather_module_inventory(be_live)
        self.assertEqual(be_live.fs_calls[-1], ("2.15.99.1", (), False))
        self.assertEqual(inv["running_fw_version"], "2.15.99.1")
        self.assertEqual(inv["available_versions"], ["2.14.1.1", "2.15.99.1"])
        self.assertEqual(len(inv["modules"]), 1)
        self.assertEqual(inv["modules"][0]["fw_version"], "2.15.99.1")
        self.assertEqual(inv["modules"][0]["location"], "FS+DSP")

        # Read-only / FS-only still defaults to running FW version via query_running_fw_version
        be_ro = _FakeBackend(dsp_ok=False)
        inv_ro = backend.gather_module_inventory(be_ro, scope="fs")
        self.assertEqual(be_ro.fs_calls[-1], ("2.15.99.1", (), False))
        self.assertEqual([m["fw_version"] for m in inv_ro["modules"]], ["2.15.99.1"])

        # Explicit "all" shows all versions on this target device without include_all_versions
        inv_all = backend.gather_module_inventory(be_live, sof_version="all")
        self.assertEqual(be_live.fs_calls[-1], ("all", (), False))
        self.assertEqual({m["fw_version"] for m in inv_all["modules"]}, {"2.14.1.1", "2.15.99.1"})

        # Explicit version stays target-scoped (include_all_versions=False)
        backend.gather_module_inventory(be_live, sof_version="2.14")
        self.assertEqual(be_live.fs_calls[-1], ("2.14", (), False))

    def test_local_cdev_running_fw_version_debugfs_fallback(self):
        with tempfile.TemporaryDirectory() as dbg:
            with open(os.path.join(dbg, "fw_version"), "w", encoding="utf-8") as f:
                f.write("2.15.99.1\n")
            be = backend.LocalCdevBackend("/dev/sof-dsp0")
            be.cdev_fd = -1
            be._sys_reader = None
            with mock.patch.object(
                backend, "_discover_debugfs_sof", return_value=(dbg, False)
            ):
                self.assertEqual(be.query_running_fw_version(), "2.15.99.1")


if __name__ == "__main__":
    unittest.main()
