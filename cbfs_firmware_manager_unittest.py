#!/usr/bin/env python3
# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Unit tests for cbfs_firmware_manager."""

import hashlib
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

import cbfs_firmware_manager


class TestToolDiscovery(unittest.TestCase):
    """Tests for tool discovery and PayloadManager.locate_keyset."""

    def test_locate_tool_explicit_path(self):
        with tempfile.TemporaryDirectory() as td:
            tool = Path(td) / "futility"
            tool.write_bytes(b"bin")
            mgr = cbfs_firmware_manager.PayloadManager(futility_path=tool)
            self.assertEqual(mgr.futility, tool)
            missing = Path(td) / "missing_tool"
            with self.assertRaises(FileNotFoundError):
                cbfs_firmware_manager.PayloadManager(futility_path=missing)

    def test_locate_tool_via_path(self):
        with mock.patch(
            "shutil.which", return_value="/usr/local/bin/futility"
        ) as mock_which:
            mgr = cbfs_firmware_manager.PayloadManager()
            self.assertEqual(mgr.futility, Path("/usr/local/bin/futility"))
        mock_which.assert_called_once_with("futility")

        with mock.patch("shutil.which", return_value=None):
            with self.assertRaisesRegex(
                FileNotFoundError, "Cannot find futility in PATH"
            ):
                cbfs_firmware_manager.PayloadManager()

    def test_locate_keyset(self):
        with tempfile.TemporaryDirectory() as td:
            futility = Path(td) / "futility"
            futility.write_bytes(b"bin")
            keyset = Path(td) / "devkeys"
            keyset.mkdir()
            mgr = cbfs_firmware_manager.PayloadManager(futility_path=futility)

            with mock.patch.object(
                cbfs_firmware_manager,
                "_DEFAULT_KEYSET_DIRS",
                (Path(td) / "missing", keyset),
            ):
                self.assertEqual(mgr.locate_keyset(), keyset)

            with mock.patch.object(
                cbfs_firmware_manager,
                "_DEFAULT_KEYSET_DIRS",
                (Path(td) / "missing",),
            ):
                with self.assertRaises(FileNotFoundError):
                    mgr.locate_keyset()


class TestPayloadManager(unittest.TestCase):
    """Tests for PayloadManager.inject_cbfs_target and CLI main()."""

    root: Path

    def run(self, result=None):
        with tempfile.TemporaryDirectory() as td:
            self.root = Path(td)
            return super().run(result)

    def setUp(self):
        self.futility = self.root / "futility"
        self.futility.write_bytes(b"bin")
        self.keyset = self.root / "devkeys"
        self.keyset.mkdir()
        self.ap_fw = self.root / "ap.bin"
        self.ap_fw.write_bytes(b"ap_image")
        self.payload_fw = self.root / "payload.bin"
        self.payload_fw.write_bytes(b"payload_data")
        self.manager = cbfs_firmware_manager.PayloadManager(
            futility_path=self.futility
        )

    @mock.patch("subprocess.check_call")
    def test_inject_ecrw_fmap_and_raw(self, mock_subproc):
        with mock.patch.object(
            self.manager, "locate_keyset", return_value=self.keyset
        ):
            self.manager.inject_cbfs_target(
                self.ap_fw, "ecrw", self.payload_fw, is_fmap_archive=True
            )
            self.manager.inject_cbfs_target(
                self.ap_fw, "ecrw.bin", self.payload_fw, is_fmap_archive=False
            )

        self.assertEqual(
            [call.args[0] for call in mock_subproc.call_args_list],
            [
                [
                    self.futility,
                    "swap_cbfs_file",
                    "-i",
                    self.ap_fw,
                    "--keyset",
                    self.keyset,
                    "-e",
                    self.payload_fw,
                ],
                [
                    self.futility,
                    "swap_cbfs_file",
                    "-i",
                    self.ap_fw,
                    "--keyset",
                    self.keyset,
                    "-r",
                    self.payload_fw,
                ],
            ],
        )

    @mock.patch("subprocess.check_call")
    def test_inject_pdc_uses_swap_cbfs_file_pdc_flag(self, mock_subproc):
        with mock.patch.object(
            self.manager, "locate_keyset", return_value=self.keyset
        ):
            self.manager.inject_cbfs_target(
                self.ap_fw, "pdcfw", self.payload_fw, is_fmap_archive=False
            )
            self.manager.inject_cbfs_target(
                self.ap_fw,
                "rtk_pdc_fw.bin",
                self.payload_fw,
                is_fmap_archive=False,
            )

        self.assertEqual(
            [call.args[0] for call in mock_subproc.call_args_list],
            [
                [
                    self.futility,
                    "swap_cbfs_file",
                    "-i",
                    self.ap_fw,
                    "--keyset",
                    self.keyset,
                    "-p",
                    f"pdcfw.bin:{self.payload_fw}",
                ],
                [
                    self.futility,
                    "swap_cbfs_file",
                    "-i",
                    self.ap_fw,
                    "--keyset",
                    self.keyset,
                    "-p",
                    f"rtk_pdc_fw.bin:{self.payload_fw}",
                ],
            ],
        )

    @mock.patch("subprocess.check_call")
    def test_inject_with_hash_override_uses_base_hash_name(self, mock_subproc):
        hash_override = self.root / "pdc.hash"
        hash_override.write_bytes(b"custom-hash")
        with mock.patch.object(
            self.manager, "locate_keyset", return_value=self.keyset
        ):
            self.manager.inject_cbfs_target(
                self.ap_fw,
                "fw_slot.bin",
                self.payload_fw,
                is_fmap_archive=False,
                hash_override=hash_override,
            )

        mock_subproc.assert_called_once_with(
            [
                self.futility,
                "swap_cbfs_file",
                "-i",
                self.ap_fw,
                "--keyset",
                self.keyset,
                f"fw_slot.bin:{self.payload_fw}",
                f"fw_slot.hash:{hash_override}",
            ],
            stdout=subprocess.DEVNULL,
        )

    def test_inject_generic_fmap_archive_ec_rw_fallback_and_version(self):
        captured_hash = []
        captured_cmd = []

        def _fake_check_call(cmd, **_kwargs):
            if cmd[1] == "dump_fmap":
                section, out_str = cmd[4].split(":", 1)
                if section == "RW_FW":
                    raise subprocess.CalledProcessError(1, cmd)
                if section == "EC_RW":
                    Path(out_str).write_bytes(b"ec_rw_payload")
                    return
                if section == "RW_FWID":
                    Path(out_str).write_bytes(b"ver-1.0")
                    return
                raise subprocess.CalledProcessError(1, cmd)
            captured_cmd.append(cmd)
            for arg in cmd:
                if isinstance(arg, str) and arg.startswith("custom.hash:"):
                    captured_hash.append(
                        Path(arg.split(":", 1)[1]).read_bytes()
                    )

        with (
            mock.patch.object(
                self.manager, "locate_keyset", return_value=self.keyset
            ),
            mock.patch("subprocess.check_call", side_effect=_fake_check_call),
        ):
            self.manager.inject_cbfs_target(
                self.ap_fw, "custom", self.payload_fw, is_fmap_archive=True
            )

        self.assertEqual(len(captured_cmd), 1)
        cmd = [str(x) for x in captured_cmd[0]]
        self.assertTrue(any(x.startswith("custom.bin:") for x in cmd))
        self.assertTrue(any(x.startswith("custom.hash:") for x in cmd))
        self.assertTrue(any(x.startswith("custom.version:") for x in cmd))
        self.assertEqual(
            captured_hash, [hashlib.sha256(b"ec_rw_payload").digest()]
        )

    def test_validation_errors_before_mutating_ap(self):
        with mock.patch("subprocess.check_call") as mock_subproc:
            with self.assertRaises(ValueError):
                self.manager.inject_cbfs_target(
                    self.ap_fw, ".bin", self.payload_fw
                )
            with self.assertRaises(FileNotFoundError):
                self.manager.inject_cbfs_target(
                    self.root / "missing_ap.bin", "pdcfw", self.payload_fw
                )
            with self.assertRaises(FileNotFoundError):
                self.manager.inject_cbfs_target(
                    self.ap_fw, "pdcfw", self.root / "missing_payload.bin"
                )
            with self.assertRaises(FileNotFoundError):
                self.manager.inject_cbfs_target(
                    self.ap_fw,
                    "pdcfw",
                    self.payload_fw,
                    hash_override=self.root / "missing.hash",
                )
            with mock.patch.object(
                cbfs_firmware_manager,
                "_DEFAULT_KEYSET_DIRS",
                (self.root / "missing_keys",),
            ):
                with self.assertRaises(FileNotFoundError):
                    self.manager.inject_cbfs_target(
                        self.ap_fw, "pdcfw", self.payload_fw
                    )
            mock_subproc.assert_not_called()

    @mock.patch(
        "subprocess.check_call",
        side_effect=subprocess.CalledProcessError(1, ["futility"]),
    )
    def test_extract_rw_payload_raises_when_sections_missing(self, _mock):
        with mock.patch.object(
            self.manager, "locate_keyset", return_value=self.keyset
        ):
            with self.assertRaisesRegex(
                RuntimeError, "Could not find RW_FW or EC_RW"
            ):
                self.manager.inject_cbfs_target(
                    self.ap_fw,
                    "custom",
                    self.payload_fw,
                    is_fmap_archive=True,
                )

    def test_main_requires_args_and_runs_local_ap(self):
        parser = cbfs_firmware_manager.get_parser()
        self.assertEqual(parser.description, cbfs_firmware_manager.__doc__)

        with self.assertRaises(SystemExit) as cm:
            cbfs_firmware_manager.main([])
        self.assertEqual(cm.exception.code, 2)

        with mock.patch("cbfs_firmware_manager.PayloadManager") as mock_mgr_cls:
            ret = cbfs_firmware_manager.main(
                [
                    "--target-name",
                    "pdcfw",
                    "--payload",
                    "pdc.bin",
                    "--hash-override",
                    "pdc.hash",
                    "--ap",
                    "ap.bin",
                ]
            )
            self.assertEqual(ret, 0)
            mock_mgr = mock_mgr_cls.return_value
            mock_mgr.inject_cbfs_target.assert_called_once_with(
                Path("ap.bin"),
                "pdcfw",
                Path("pdc.bin"),
                is_fmap_archive=False,
                hash_override=Path("pdc.hash"),
            )


class TestAdbDeviceManager(unittest.TestCase):
    """Tests for AdbDeviceManager and --adb-dut CLI flow."""

    @mock.patch("subprocess.check_call")
    def test_pull_ap_fw_success_and_cleanup(self, mock_subproc):
        adb_mgr = cbfs_firmware_manager.AdbDeviceManager("SERIAL123")
        adb_mgr.pull_ap_fw(Path("/tmp/local_ap.bin"))

        self.assertEqual(
            [call.args[0] for call in mock_subproc.call_args_list],
            [
                [
                    "adb",
                    "-s",
                    "SERIAL123",
                    "shell",
                    "futility",
                    "read",
                    "/data/local/tmp/apfw.bin",
                ],
                [
                    "adb",
                    "-s",
                    "SERIAL123",
                    "pull",
                    "/data/local/tmp/apfw.bin",
                    "/tmp/local_ap.bin",
                ],
                [
                    "adb",
                    "-s",
                    "SERIAL123",
                    "shell",
                    "rm",
                    "-f",
                    "/data/local/tmp/apfw.bin",
                ],
            ],
        )

    @mock.patch("subprocess.check_call")
    def test_push_and_flash_success_and_cleanup(self, mock_subproc):
        adb_mgr = cbfs_firmware_manager.AdbDeviceManager("SERIAL123")
        adb_mgr.push_and_flash(Path("/tmp/ap_mod.bin"))

        self.assertEqual(
            [call.args[0] for call in mock_subproc.call_args_list],
            [
                [
                    "adb",
                    "-s",
                    "SERIAL123",
                    "push",
                    "/tmp/ap_mod.bin",
                    "/data/local/tmp/apfw_mod.bin",
                ],
                [
                    "adb",
                    "-s",
                    "SERIAL123",
                    "shell",
                    "futility",
                    "update",
                    "-i",
                    "/data/local/tmp/apfw_mod.bin",
                ],
                [
                    "adb",
                    "-s",
                    "SERIAL123",
                    "shell",
                    "rm",
                    "-f",
                    "/data/local/tmp/apfw_mod.bin",
                ],
            ],
        )

    @mock.patch("subprocess.check_call")
    def test_pull_ap_fw_cleans_up_on_read_or_pull_error(self, mock_subproc):
        for fail_token in ("read", "pull"):
            with self.subTest(fail_token=fail_token):
                mock_subproc.reset_mock()

                def _fail(cmd, _tok=fail_token, **_kwargs):
                    if _tok in cmd:
                        raise subprocess.CalledProcessError(1, cmd)

                mock_subproc.side_effect = _fail
                adb_mgr = cbfs_firmware_manager.AdbDeviceManager("SERIAL123")
                with self.assertRaises(subprocess.CalledProcessError):
                    adb_mgr.pull_ap_fw(Path("/tmp/local_ap.bin"))

                self.assertEqual(
                    mock_subproc.call_args_list[-1].args[0],
                    [
                        "adb",
                        "-s",
                        "SERIAL123",
                        "shell",
                        "rm",
                        "-f",
                        "/data/local/tmp/apfw.bin",
                    ],
                )

    @mock.patch("subprocess.check_call")
    def test_push_and_flash_cleans_up_on_push_or_update_error(
        self, mock_subproc
    ):
        for fail_token in ("push", "update"):
            with self.subTest(fail_token=fail_token):
                mock_subproc.reset_mock()

                def _fail(cmd, _tok=fail_token, **_kwargs):
                    if _tok in cmd:
                        raise subprocess.CalledProcessError(1, cmd)

                mock_subproc.side_effect = _fail
                adb_mgr = cbfs_firmware_manager.AdbDeviceManager("SERIAL123")
                with self.assertRaises(subprocess.CalledProcessError):
                    adb_mgr.push_and_flash(Path("/tmp/ap_mod.bin"))

                self.assertEqual(
                    mock_subproc.call_args_list[-1].args[0],
                    [
                        "adb",
                        "-s",
                        "SERIAL123",
                        "shell",
                        "rm",
                        "-f",
                        "/data/local/tmp/apfw_mod.bin",
                    ],
                )

    @mock.patch("subprocess.check_call")
    def test_cleanup_failure_does_not_mask_primary_error(self, mock_subproc):
        def _fail_both(cmd, **_kwargs):
            if "pull" in cmd:
                raise subprocess.CalledProcessError(2, cmd)
            if "rm" in cmd:
                raise subprocess.CalledProcessError(9, cmd)

        mock_subproc.side_effect = _fail_both
        adb_mgr = cbfs_firmware_manager.AdbDeviceManager("SERIAL123")
        with self.assertRaises(subprocess.CalledProcessError) as ctx:
            adb_mgr.pull_ap_fw(Path("/tmp/local_ap.bin"))
        self.assertEqual(ctx.exception.returncode, 2)

    def test_main_with_adb_dut_and_mutual_exclusion(self):
        with self.assertRaises(SystemExit) as cm:
            cbfs_firmware_manager.main(
                [
                    "--target-name",
                    "ecrw",
                    "--payload",
                    "ec.bin",
                    "--ap",
                    "ap.bin",
                    "--adb-dut",
                    "SERIAL123",
                ]
            )
        self.assertEqual(cm.exception.code, 2)

        with (
            mock.patch("cbfs_firmware_manager.PayloadManager") as mock_mgr_cls,
            mock.patch(
                "cbfs_firmware_manager.AdbDeviceManager"
            ) as mock_adb_cls,
        ):
            ret = cbfs_firmware_manager.main(
                [
                    "--target-name",
                    "ecrw",
                    "--payload",
                    "ec.bin",
                    "--is-fmap-archive",
                    "--adb-dut",
                    "SERIAL123",
                ]
            )
            self.assertEqual(ret, 0)

        mock_adb_cls.assert_called_once_with("SERIAL123")
        mock_adb = mock_adb_cls.return_value
        mock_adb.pull_ap_fw.assert_called_once()
        local_ap = mock_adb.pull_ap_fw.call_args.args[0]
        mock_mgr = mock_mgr_cls.return_value
        mock_mgr.inject_cbfs_target.assert_called_once_with(
            local_ap,
            "ecrw",
            Path("ec.bin"),
            is_fmap_archive=True,
            hash_override=None,
        )
        mock_adb.push_and_flash.assert_called_once_with(local_ap)


if __name__ == "__main__":
    unittest.main()
