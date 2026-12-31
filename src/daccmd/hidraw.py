# SPDX-License-Identifier: Apache-2.0
"""Find USB HID devices through sysfs and talk to them over /dev/hidraw*. Stdlib only."""

from __future__ import annotations

import os
import select
import time
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class HidNode:
    path: str          # /dev/hidrawN
    vid: int
    pid: int
    name: str          # HID_NAME from the kernel
    phys: str          # usb-0000:00:14.0-2/input0, stable per port

    @property
    def node(self) -> str:
        return os.path.basename(self.path)


def enumerate_hidraw() -> list[HidNode]:
    out = []
    for d in sorted(Path("/sys/class/hidraw").glob("hidraw*"), key=lambda p: int(p.name[6:])):
        try:
            uevent = (d / "device" / "uevent").read_text()
        except OSError:
            continue
        kv = dict(line.split("=", 1) for line in uevent.splitlines() if "=" in line)
        try:
            _bus, vid, pid = kv["HID_ID"].split(":")
        except (KeyError, ValueError):
            continue
        out.append(HidNode(f"/dev/{d.name}", int(vid, 16), int(pid, 16), kv.get("HID_NAME", ""), kv.get("HID_PHYS", "")))
    return out


class HidrawLink:
    """One open hidraw node. Reports are sent as [report_id] + payload, zero-padded to `size` bytes after the id."""

    def __init__(self, path: str, report_id: int, size: int = 63):
        self.path, self.report_id, self.size = path, report_id, size
        self.fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)

    def close(self) -> None:
        os.close(self.fd)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def drain(self) -> None:
        while select.select([self.fd], [], [], 0)[0]:
            try:
                os.read(self.fd, 256)
            except BlockingIOError:
                break

    def send(self, payload: bytes) -> None:
        if len(payload) > self.size:
            raise ValueError("report too long")
        os.write(self.fd, bytes([self.report_id]) + payload + bytes(self.size - len(payload)))

    def recv(self, timeout: float) -> bytes | None:
        """The next input report on our report id (id stripped), or None on timeout."""
        end = time.monotonic() + timeout
        while (left := end - time.monotonic()) > 0:
            if not select.select([self.fd], [], [], left)[0]:
                return None
            try:
                r = os.read(self.fd, 256)
            except BlockingIOError:
                continue
            if r and r[0] == self.report_id:
                return r[1:]
        return None
