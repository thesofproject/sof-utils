# SPDX-License-Identifier: BSD-3-Clause
import argparse
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import sys
import unittest
from unittest import mock

TOP_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if TOP_DIR not in sys.path:
    sys.path.insert(0, TOP_DIR)

import backend  # noqa: E402


def _load_script(name: str, filename: str):
    path = os.path.join(TOP_DIR, filename)
    loader = importlib.machinery.SourceFileLoader(name, path)
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _fake_discover_dbg(self):
    self.debugfs_root = "/sys/kernel/debug/sof"
    self.debugfs_perm_denied = False
    return True


_NO_HW = {
    "bdf": "",
    "driver": "",
    "platform": "",
    "card_index": -1,
    "pci_path": "",
    "card_dev_path": "",
}
_WITH_HW = {
    "bdf": "0000:00:1f.3",
    "driver": "sof-audio-pci-intel-mtl",
    "platform": "ARL",
    "card_index": 0,
    "pci_path": "/sys/bus/pci/devices/0000:00:1f.3",
    "card_dev_path": "",
}


class LocalDeviceNoticesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cli = _load_script("sof_top_cli_notice_test", "sof-top-cli")
        try:
            cls.ui = _load_script("sof_top_ui_notice_test", "sof-top")
        except Exception:
            cls.ui = None

    def test_no_devices_present(self):
        with mock.patch.object(backend, "_discover_sof_pci_and_card", return_value=_NO_HW), \
             mock.patch.object(backend, "_discover_debugfs_sof", return_value=(None, False)), \
             mock.patch("os.path.exists", return_value=False):
            p = backend.probe_local_sof_device()
            self.assertFalse(p["available"])
            self.assertEqual(p["mode"], "none")
            self.assertIn("/dev/sof-dsp0", p["reason"])
            be = backend.LocalCdevBackend("auto")
            self.assertFalse(be.connect())
            self.assertIn("/dev/sof-dsp0", be.last_error)

    def test_debugfs_without_cdev_warns_on_cli_wake(self):
        with mock.patch.object(backend, "_discover_sof_pci_and_card", return_value=_WITH_HW), \
             mock.patch.object(backend, "_discover_debugfs_sof", return_value=("/sys/kernel/debug/sof", False)), \
             mock.patch("os.path.exists", side_effect=lambda x: not str(x).startswith("/dev/sof-dsp")), \
             mock.patch.object(backend._LocalSysfsDebugfsReader, "discover", _fake_discover_dbg):
            be = backend.LocalCdevBackend("auto")
            self.assertTrue(be.connect(), be.last_error)
            self.assertTrue(be.is_read_only)
            self.assertEqual(be.last_error, "")
            self.assertIn("/dev/sof-dsp0 not present", be.last_note)

            snap = backend.TelemetrySnapshot(
                timestamp=1.0,
                connected=True,
                platform="ARL",
                fw_version="2.15",
                fw_state=7,
                fw_state_name="FW_STATE_RUNNING",
            )
            with mock.patch.object(self.cli, "build_backend_for_target", return_value=be), \
                 mock.patch.object(be, "poll_telemetry", return_value=snap):
                out_s, err_s = io.StringIO(), io.StringIO()
                with mock.patch.object(sys, "argv", ["sof-top-cli", "--wake", "--format", "json"]), \
                     contextlib.redirect_stdout(out_s), contextlib.redirect_stderr(err_s):
                    rc = self.cli.main()
                self.assertEqual(rc, 0, err_s.getvalue())
                self.assertIn("WARNING: /dev/sof-dsp0 not present", err_s.getvalue())
                self.assertIn("WARNING: --wake ignored", err_s.getvalue())
                payload = json.loads(out_s.getvalue())
                self.assertEqual(payload["summary"]["last_error"], "")

    def test_cdev_only_auto_and_explicit_sysfs_error(self):
        with mock.patch.object(backend, "_discover_sof_pci_and_card", return_value=_NO_HW), \
             mock.patch.object(backend, "_discover_debugfs_sof", return_value=(None, False)), \
             mock.patch("os.path.exists", side_effect=lambda x: str(x) == "/dev/sof-dsp0"), \
             mock.patch("os.access", return_value=True), \
             mock.patch.object(backend._LocalSysfsDebugfsReader, "discover", return_value=False):
            # Explicit debugfs/sysfs mode must report SysFS/DebugFS unavailability and suggest cdev/auto
            for mode_spec in ("debugfs", "sysfs", "/sys/kernel/debug/sof"):
                be_ro = backend.LocalCdevBackend(mode_spec)
                self.assertFalse(be_ro.connect())
                self.assertIn("unavailable", be_ro.last_error)
                self.assertIn("--local /dev/sof-dsp0", be_ro.last_error)
                self.assertNotEqual(be_ro.last_error, "Local CDEV (/dev/sof-dsp0)")

            # Auto mode falls back cleanly to /dev/sof-dsp0
            with mock.patch("os.open", return_value=42) as m_open, mock.patch("os.close") as m_close:
                be_auto = backend.LocalCdevBackend("auto")
                self.assertTrue(be_auto.connect(), be_auto.last_error)
                self.assertEqual(be_auto.mode, "cdev")
                self.assertFalse(be_auto.is_read_only)
                self.assertIn("DebugFS", be_auto.last_note)
                m_open.assert_called_once_with("/dev/sof-dsp0", os.O_RDWR)
                be_auto.close()
                m_close.assert_called_once_with(42)

    def test_polling_permission_notes_emitted_once_in_cli_and_headless(self):
        snap = backend.TelemetrySnapshot(
            timestamp=1.0,
            connected=True,
            platform="ARL",
            fw_version="2.15",
            fw_state=7,
            fw_state_name="FW_STATE_RUNNING",
        )

        class _PollNoteBackend(backend.LocalCdevBackend):
            def __init__(self):
                super().__init__("auto")
                self.calls = 0

            def connect(self) -> bool:
                self.is_read_only = True
                self.transport_label = "Local DebugFS/SysFS (/sys/kernel/debug/sof, RO)"
                self.last_error = ""
                self.last_note = "/dev/sof-dsp0 not present (PM wake/hold-d0 and IOCTL stats unavailable)"
                return True

            def poll_telemetry(self, force_full: bool = False, wake_dsp: bool = False):
                self.calls += 1
                self.last_error = ""
                if self.calls == 1:
                    self.last_note = (
                        "/dev/sof-dsp0 not present (PM wake/hold-d0 and IOCTL stats unavailable); "
                        "fw_regs permission denied"
                    )
                else:
                    self.last_note = (
                        "/dev/sof-dsp0 not present (PM wake/hold-d0 and IOCTL stats unavailable); "
                        "fw_regs permission denied; exception permission denied"
                    )
                return snap

        # CLI multi-sample run emits connect note + each newly seen polling note once
        be_cli = _PollNoteBackend()
        with mock.patch.object(self.cli, "build_backend_for_target", return_value=be_cli):
            out_s, err_s = io.StringIO(), io.StringIO()
            with mock.patch.object(sys, "argv", ["sof-top-cli", "--local", "auto", "--count", "3", "--interval", "10", "--format", "jsonl"]), \
                 contextlib.redirect_stdout(out_s), contextlib.redirect_stderr(err_s):
                rc = self.cli.main()
        self.assertEqual(rc, 0, err_s.getvalue())
        err_txt = err_s.getvalue()
        self.assertEqual(err_txt.count("/dev/sof-dsp0 not present"), 1, err_txt)
        self.assertEqual(err_txt.count("fw_regs permission denied"), 1, err_txt)
        self.assertEqual(err_txt.count("exception permission denied"), 1, err_txt)
        for ln in out_s.getvalue().strip().splitlines():
            self.assertEqual(json.loads(ln)["summary"]["last_error"], "")

        # Headless UI render also emits polling permission notes once
        if self.ui is not None:
            be_ui = _PollNoteBackend()
            args = argparse.Namespace(
                target="local:auto",
                port=1973,
                wake=False,
                render_png="/tmp/test_sof_top_render.png",
                render_width=1440,
                render_height=880,
            )
            with mock.patch.object(self.ui, "_build_backend_for_target", return_value=be_ui), \
                 mock.patch.object(self.ui, "render_user_dashboard_to_png", return_value="/tmp/test_sof_top_render.png"):
                out_u, err_u = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out_u), contextlib.redirect_stderr(err_u):
                    rc_u = self.ui.run_headless_render(args)
            self.assertEqual(rc_u, 0, err_u.getvalue())
            err_u_txt = err_u.getvalue()
            self.assertEqual(err_u_txt.count("/dev/sof-dsp0 not present"), 1, err_u_txt)
            self.assertEqual(err_u_txt.count("fw_regs permission denied"), 1, err_u_txt)
            self.assertEqual(err_u_txt.count("exception permission denied"), 1, err_u_txt)


if __name__ == "__main__":
    unittest.main()
