# SPDX-License-Identifier: Apache-2.0
"""FiiO / SnowSky vendor HID protocol (report 7).

Frame: HDR1 HDR2 00 SEQ CMD LEN DATA... CRC EE
  GET  = BB 0B, SET = AA 0A; the device answers a GET with BB 0B and echoes a SET with AA 0A.
  CRC  = CRC-8/MAXIM over every byte before it (as FiiO's own web app computes it).
Replies carry stale bytes after EE; only LEN bytes of DATA count.

Command map and value meanings come from Chronosauros/contour (Apache-2.0), whose Melody
settings were written, read back and restored on real hardware, and jeromeof/devicePEQ (0BSD).
This file is a Python rewrite of Contour's FiioFrames.kt, DacWrite.kt and DacSettings.kt;
changed from the original, see NOTICE.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Callable

from .hidraw import HidrawLink
from .peq import Band, Bank

GET, SET = (0xBB, 0x0B), (0xAA, 0x0A)
END = 0xEE

# Never sent as a SET, whatever else says so: SAVE / reset / rename / factory reset and friends.
# Renaming (0x30) goes only through FiioSession.set_slot_name, which validates slot and name.
NEVER_SET = {0x00, 0x19, 0x1A, 0x1B, 0x1C, 0x21, 0x30, 0x4F}
CMD_NAME = 0x30
NAME_RE = re.compile(r"[A-Z0-9]+")


def crc8_maxim(data: bytes) -> int:
    crc = 0
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0x8C if crc & 1 else crc >> 1
    return crc


def frame(hdr: tuple[int, int], cmd: int, data: bytes = b"") -> bytes:
    body = bytes([hdr[0], hdr[1], 0, 0, cmd, len(data)]) + data
    return body + bytes([crc8_maxim(body), END])


class ProtocolError(Exception):
    pass


class FiioSession:
    def __init__(self, link: HidrawLink):
        self.link = link

    def _exchange(self, hdr: tuple[int, int], cmd: int, data: bytes, timeout: float) -> bytes:
        self.link.drain()
        self.link.send(frame(hdr, cmd, data))
        end = time.monotonic() + timeout
        while (left := end - time.monotonic()) > 0:
            r = self.link.recv(left)
            if r is None:
                break
            if len(r) >= 6 and (r[0], r[1]) == hdr and r[4] == cmd:
                n = r[5]
                if len(r) < 6 + n:
                    raise ProtocolError(f"short reply to {cmd:#04x}")
                return bytes(r[6:6 + n])
        raise ProtocolError(f"no reply to {'GET' if hdr == GET else 'SET'} {cmd:#04x}")

    def get(self, cmd: int, args: bytes = b"", timeout: float = 0.5) -> bytes:
        return self._exchange(GET, cmd, args, timeout)

    def set(self, cmd: int, data: bytes, timeout: float = 1.5) -> bytes:
        if cmd in NEVER_SET:
            raise ProtocolError(f"refusing to send SET {cmd:#04x}: on the never-send list")
        return self._exchange(SET, cmd, data, timeout)

    def set_slot_name(self, slot: int, name: str, allowed_slots: list[int], length: int) -> bytes:
        """The one path that may send CMD_NAME (0x30, on the never-send list for plain set()).

        SnowSky: SET 0x30 <slot id> <name>, A-Z / 0-9 only, at most `length` bytes. The full field is
        always written, NUL padded: a shorter write can leave a stray byte in the field (contour, 25.10.2026).
        """
        if slot not in allowed_slots:
            raise ProtocolError(f"refusing to rename slot {slot}: not a USER slot")
        if not NAME_RE.fullmatch(name) or len(name) > length:
            raise ProtocolError(f"refusing name {name!r}: 1..{length} characters, A-Z and 0-9")
        return self._exchange(SET, CMD_NAME, bytes([slot]) + name.encode() + bytes(length - len(name)), 1.5)


# ---------------------------------------------------------------- settings model

@dataclass
class Setting:
    attr: str
    label: str
    cmd: int
    kind: str                      # choice | level | balance | toggle | name
    writable: bool
    options: list[str] | dict[int, str] = field(default_factory=list)   # choice/toggle: option name by wire value
    aliases: dict[str, int] = field(default_factory=dict)
    lo: int = 0
    hi: int = 0
    nbytes: int = 1
    note: str = ""
    hi_from: Callable[[dict[str, int]], int] | None = None   # level whose top depends on other settings
    slot: int | None = None        # name: the preset slot it names (also the GET argument)

    def __post_init__(self):
        if isinstance(self.options, list):
            self.options = dict(enumerate(self.options))

    def get_args(self) -> bytes:
        return bytes([self.slot]) if self.kind == "name" else b""

    # -- decode / encode
    def decode(self, data: bytes) -> int | str:
        if self.kind == "name":
            if data[0] != self.slot:
                raise ProtocolError(f"name reply for slot {data[0]}, asked for {self.slot}")
            field_ = data[1:1 + self.hi]
            return field_.split(b"\0", 1)[0].decode("ascii", "replace")
        if self.kind == "balance":
            left, right = data[0], data[1]
            return -right if right else left        # (0, n) = L n, (n, 0) = R n  (contour, checked against FiiO Control)
        return data[0]

    def encode(self, v: int) -> bytes:
        if self.kind == "balance":
            return bytes([0, -v]) if v < 0 else bytes([v, 0])
        return bytes([v])

    def show(self, v) -> str:
        if self.kind == "name":
            return v or "(empty)"
        if self.kind in ("choice", "toggle"):
            return self.options.get(v, f"unknown({v})")
        if self.kind == "balance":
            return "center" if v == 0 else (f"L{-v}" if v < 0 else f"R{v}")
        return str(v)

    def top(self, state: dict[str, int]) -> int:
        return self.hi_from(state) if self.hi_from else self.hi

    def choices_text(self, state: dict[str, int]) -> str:
        if self.kind == "name":
            return f"A-Z 0-9, 1..{self.hi} chars"
        if self.kind in ("choice", "toggle"):
            return "|".join(self.options.values())
        if self.kind == "balance":
            return f"L{self.hi}..center..R{self.hi}"
        return f"{self.lo}..{self.top(state)}"

    def parse(self, text: str, current, state: dict[str, int]):
        if self.kind == "name":
            name = text.strip().upper()          # the DAC upper-cases anyway
            if not NAME_RE.fullmatch(name) or len(name) > self.hi:
                raise ValueError(f"{self.attr}: '{text}' must be 1..{self.hi} characters, A-Z and 0-9 only")
            return name
        t = text.strip().lower()
        if self.kind in ("choice", "toggle"):
            names = {o.lower(): i for i, o in self.options.items()} | self.aliases
            if t in names:
                return names[t]
            if t.isdigit() and int(t) in self.options:
                return int(t)
            raise ValueError(f"{self.attr}: '{text}' is not one of {self.choices_text(state)}")
        if self.kind == "balance":
            if t in ("c", "center", "centre", "0"):
                v = 0
            elif t[:1] in ("l", "r") and t[1:].isdigit():
                v = int(t[1:]) * (-1 if t[0] == "l" else 1)
            else:
                try:
                    v = int(t)
                except ValueError:
                    raise ValueError(f"{self.attr}: use L<n>, R<n>, center or a signed number") from None
            if not -self.hi <= v <= self.hi:
                raise ValueError(f"{self.attr}: {text} is outside L{self.hi}..R{self.hi}")
            return v
        # level: absolute, or relative with a leading + / -
        try:
            v = (current or 0) + int(t) if t[:1] in "+-" else int(t)
        except ValueError:
            raise ValueError(f"{self.attr}: '{text}' is not a number") from None
        if t[:1] in "+-" and current is None:
            raise ValueError(f"{self.attr}: current value unknown, give an absolute value")
        top = self.top(state)
        if not self.lo <= v <= top:
            raise ValueError(f"{self.attr}: {v} is outside {self.lo}..{top}")
        return v


@dataclass
class Info:
    attr: str
    label: str
    cmd: int
    fmt: Callable[[bytes], str]


SAMPLE_RATES = ["32 kHz", "44.1 kHz", "48 kHz", "88.2 kHz", "96 kHz", "176.4 kHz", "192 kHz", "352.8 kHz",
                "384 kHz", "705.6 kHz", "768 kHz", "DSD64", "DSD128", "DSD256", "DSD512"]


def _fw(d: bytes) -> str:
    return ".".join(str(b) for b in d[:3])


def _rate(d: bytes) -> str:
    return SAMPLE_RATES[d[0]] if d[0] < len(SAMPLE_RATES) else f"unknown({d[0]})"


# ---------------------------------------------------------------- PEQ (read-only)

FILTER_TYPES = ["PK", "LS", "HS", "BP", "LP", "HP", "AP"]
CMD_BAND, CMD_SLOT, CMD_PREAMP, CMD_COUNT = 0x15, 0x16, 0x17, 0x18


@dataclass
class PeqSpec:
    """Per-model PEQ facts (see the device page under docs/devices/)."""
    slots: dict[int, str]
    user_slots: list[int]
    bypass_slot: int | None
    preamp_offset_db: float = 0.0          # register = heard preamp + offset (on USER slots)
    shelf_q_scale: float = 1.0             # register Q = heard Q * scale for LS / HS
    name_length: int = 0                   # 0 = the DAC stores no slot names


def _s16(hi: int, lo: int) -> int:
    v = (hi << 8) | lo
    return v - 0x10000 if v & 0x8000 else v


def read_peq(s: FiioSession, spec: PeqSpec) -> dict:
    """The active preset as the device stores it, plus the bank as heard (Bank)."""
    slot = s.get(CMD_SLOT)[0]
    pre = _s16(*s.get(CMD_PREAMP)[:2]) / 10
    count = s.get(CMD_COUNT)[0]
    raw, bands = [], []
    for i in range(count):
        d = s.get(CMD_BAND, bytes([i]))
        t = FILTER_TYPES[d[7]] if d[7] < len(FILTER_TYPES) else f"?{d[7]}"
        q_reg = ((d[5] << 8) | d[6]) / 100
        b = {"band": d[0] + 1, "type": t, "freq_hz": (d[3] << 8) | d[4], "gain_db": _s16(d[1], d[2]) / 10, "q_register": q_reg}
        raw.append(b)
        q = q_reg / spec.shelf_q_scale if t in ("LS", "HS") else q_reg
        bands.append(Band(t, b["freq_hz"], b["gain_db"], round(q, 3)))
    names = {}
    if spec.name_length:                       # names are read after the slot and bands (contour's order)
        for u in spec.user_slots:
            try:
                d = s.get(CMD_NAME, bytes([u]))
                if d and d[0] == u:
                    names[u] = d[1:1 + spec.name_length].split(b"\0", 1)[0].decode("ascii", "replace")
            except ProtocolError:
                pass
    known = slot in spec.user_slots            # the preamp law is measured on USER slots only
    return {
        "slot": slot,
        "slot_name": spec.slots.get(slot, f"slot {slot}"),
        "slot_label": names.get(slot) or None,
        "eq_off": slot == spec.bypass_slot,
        "preamp_register_db": pre,
        "preamp_db": round(pre - spec.preamp_offset_db, 1) if known else None,
        "bands": raw,
        "names": {spec.slots.get(u, str(u)): n for u, n in names.items()},
        "bank": Bank(round(pre - spec.preamp_offset_db, 1) if known else None, bands),
    }
