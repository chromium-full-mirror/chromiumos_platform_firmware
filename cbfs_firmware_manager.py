#!/usr/bin/env python3
# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Host-side CBFS Firmware Manager for ChromeOS and Android Linux (AL).

Provides a Python CLI and library delegating CBFS payload injection (EC,
PDC, and generic payloads) and vboot re-signing to `futility swap_cbfs_file`.
For on-device Android (AL) environments without Python, use `futility
swap_cbfs_file` directly or `posix_cbfs_firmware_manager.sh`.
"""

import argparse
from collections.abc import Sequence
import hashlib
import logging
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


_ECRW_TARGET_NAME = "ecrw"
_ADB_REMOTE_TMP_DIR = "/data/local/tmp"

_DEFAULT_KEYSET_DIRS = (
    Path("/usr/share/vboot/devkeys"),
    Path("/vendor/etc/vboot/devkeys"),
    Path(__file__).resolve().parent.parent
    / "vboot_reference"
    / "tests"
    / "devkeys",
)


def _locate_tool(binary_name: str, user_path: Path | None = None) -> Path:
    """Locates an external binary via explicit path or PATH."""
    if user_path is not None:
        if not user_path.is_file():
            raise FileNotFoundError(
                f"Specified {binary_name} path does not exist: {user_path}"
            )
        return user_path

    if resolved := shutil.which(binary_name):
        return Path(resolved)

    raise FileNotFoundError(f"Cannot find {binary_name} in PATH.")


def _hash_sha256(file_path: Path) -> bytes:
    """Calculates raw 32-byte SHA-256 digest of a file."""
    hasher = hashlib.sha256()
    with file_path.open("rb") as f:
        while chunk := f.read(65536):
            hasher.update(chunk)
    return hasher.digest()


class PayloadManager:
    """Manages CBFS payload extraction, injection, and vboot signing."""

    def __init__(self, futility_path: Path | None = None):
        self.futility = _locate_tool("futility", futility_path)

    def locate_keyset(self) -> Path:
        """Finds the vboot devkeys directory."""
        for path in _DEFAULT_KEYSET_DIRS:
            if path.is_dir():
                return path
        raise FileNotFoundError("Could not locate vboot devkeys")

    def _dump_fmap_extract(self, fw: Path, section: str, out: Path) -> bool:
        """Extracts a single FMAP section via `futility dump_fmap -x`."""
        try:
            subprocess.check_call(
                [self.futility, "dump_fmap", "-x", fw, f"{section}:{out}"],
                stderr=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
            )
            return True
        except subprocess.CalledProcessError:
            return False

    def _extract_rw_payload(
        self, fw_archive: Path, out_dir: Path
    ) -> tuple[Path, Path | None]:
        """Extracts RW section and optional RW_FWID from an FMAP archive."""
        rw_out = out_dir / "extracted_rw.bin"
        if not self._dump_fmap_extract(fw_archive, "RW_FW", rw_out):
            if not self._dump_fmap_extract(fw_archive, "EC_RW", rw_out):
                raise RuntimeError(
                    f"Could not find RW_FW or EC_RW in {fw_archive}"
                )

        ver_out = out_dir / "extracted_rw.version"
        has_ver = self._dump_fmap_extract(fw_archive, "RW_FWID", ver_out)
        return rw_out, ver_out if has_ver else None

    def inject_cbfs_target(
        self,
        ap_fw: Path,
        target_name: str,
        payload_fw: Path,
        is_fmap_archive: bool = False,
        hash_override: Path | None = None,
    ) -> None:
        """Injects a firmware payload and its hash into AP CBFS regions."""
        base_name = target_name.removesuffix(".bin")
        if not base_name:
            raise ValueError(f"Invalid CBFS target name: {target_name!r}")
        if not ap_fw.is_file():
            raise FileNotFoundError(f"AP firmware not found: {ap_fw}")
        if not payload_fw.is_file():
            raise FileNotFoundError(f"Payload firmware not found: {payload_fw}")
        if hash_override is not None and not hash_override.is_file():
            raise FileNotFoundError(
                f"Specified hash override file does not exist: {hash_override}"
            )

        keyset = self.locate_keyset()
        actual_name = (
            base_name if base_name == _ECRW_TARGET_NAME else f"{base_name}.bin"
        )
        base_cmd: list[Path | str] = [
            self.futility,
            "swap_cbfs_file",
            "-i",
            ap_fw,
            "--keyset",
            keyset,
        ]

        if base_name == _ECRW_TARGET_NAME and hash_override is None:
            flag = "-e" if is_fmap_archive else "-r"
            logging.info("Swapping EC RW payload into %s", ap_fw)
            subprocess.check_call(
                [*base_cmd, flag, payload_fw], stdout=subprocess.DEVNULL
            )
            return

        if not is_fmap_archive and hash_override is None:
            logging.info("Swapping PDC target %s into %s", actual_name, ap_fw)
            subprocess.check_call(
                [*base_cmd, "-p", f"{actual_name}:{payload_fw}"],
                stdout=subprocess.DEVNULL,
            )
            return

        with tempfile.TemporaryDirectory() as td:
            temp_dir = Path(td)
            final_rw = payload_fw
            final_ver: Path | None = None
            if is_fmap_archive:
                final_rw, final_ver = self._extract_rw_payload(
                    payload_fw, temp_dir
                )

            if hash_override is not None:
                hash_path = hash_override
            else:
                hash_path = temp_dir / f"{base_name}.hash"
                hash_path.write_bytes(_hash_sha256(final_rw))

            entries = [
                f"{actual_name}:{final_rw}",
                f"{base_name}.hash:{hash_path}",
            ]
            if final_ver is not None and final_ver.is_file():
                entries.append(f"{base_name}.version:{final_ver}")

            logging.info("Swapping CBFS target %s into %s", actual_name, ap_fw)
            subprocess.check_call(
                [*base_cmd, *entries], stdout=subprocess.DEVNULL
            )


class AdbDeviceManager:
    """Manages adb connection and remote futility operations for AL devices."""

    def __init__(self, serial: str, remote_dir: str = _ADB_REMOTE_TMP_DIR):
        self.serial = serial
        self.remote_dir = remote_dir

    def _adb(self, *args: str) -> None:
        cmd = ["adb", "-s", self.serial, *args]
        subprocess.check_call(cmd, stdout=subprocess.DEVNULL)

    def _remove_remote(self, remote_path: str) -> None:
        try:
            self._adb("shell", "rm", "-f", remote_path)
        except subprocess.CalledProcessError as e:
            logging.warning(
                "Failed to clean up remote temp file %s: %s", remote_path, e
            )

    def pull_ap_fw(self, local_out: Path) -> None:
        """Reads AP SPI flash on the DUT and pulls it to `local_out`."""
        remote_path = f"{self.remote_dir}/apfw.bin"
        try:
            logging.info("Reading SPI flash via ADB futility...")
            self._adb("shell", "futility", "read", remote_path)
            logging.info("Pulling AP firmware to host...")
            self._adb("pull", remote_path, str(local_out))
        finally:
            self._remove_remote(remote_path)

    def push_and_flash(self, local_fw: Path) -> None:
        """Pushes `local_fw` to the DUT and flashes it via `futility update`."""
        remote_path = f"{self.remote_dir}/apfw_mod.bin"
        try:
            logging.info("Pushing modified firmware to DUT...")
            self._adb("push", str(local_fw), remote_path)
            logging.info("Flashing SPI via ADB futility...")
            self._adb("shell", "futility", "update", "-i", remote_path)
        finally:
            self._remove_remote(remote_path)


def get_parser() -> argparse.ArgumentParser:
    """Creates the CLI argument parser."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--target-name",
        type=str,
        required=True,
        help="CBFS target name (e.g. ecrw, pdcfw, rtk_pdc_fw.bin)",
    )
    parser.add_argument(
        "--payload",
        type=Path,
        required=True,
        help="Firmware payload (FMAP archive or raw binary)",
    )
    parser.add_argument(
        "--is-fmap-archive",
        action="store_true",
        help="Set if payload has FMAP structure requiring RW extraction",
    )
    parser.add_argument(
        "--hash-override",
        type=Path,
        help="Optional precomputed companion .hash binary file",
    )
    target_group = parser.add_mutually_exclusive_group(required=True)
    target_group.add_argument(
        "--ap",
        type=Path,
        help="Local AP firmware image to modify inline",
    )
    target_group.add_argument(
        "--adb-dut",
        type=str,
        help="ADB serial to pull SPI, inject payload, and flash back",
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for local or ADB-connected CBFS firmware injection."""
    parser = get_parser()
    opts = parser.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if opts.verbose else logging.INFO)

    manager = PayloadManager()
    if opts.ap is not None:
        manager.inject_cbfs_target(
            opts.ap,
            opts.target_name,
            opts.payload,
            is_fmap_archive=opts.is_fmap_archive,
            hash_override=opts.hash_override,
        )
    else:
        adb_mgr = AdbDeviceManager(opts.adb_dut)
        with tempfile.TemporaryDirectory() as td:
            local_ap = Path(td) / "dut_ap.bin"
            adb_mgr.pull_ap_fw(local_ap)
            manager.inject_cbfs_target(
                local_ap,
                opts.target_name,
                opts.payload,
                is_fmap_archive=opts.is_fmap_archive,
                hash_override=opts.hash_override,
            )
            adb_mgr.push_and_flash(local_ap)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
