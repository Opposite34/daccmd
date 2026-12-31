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
CMD_SAVE = 0x19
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

    def save_bank(self, slot: int, allowed_slots: list[int], settle: float = 0.8) -> None:
        """The one path that may send SAVE (0x19, on the never-send list for plain set()).

        SnowSky answers SAVE with a short `00 EE` frame instead of an AA echo, so any reply (or none) is
        accepted here; the caller proves the save by reading the slot back afterwards.
        """
        if slot not in allowed_slots:
            raise ProtocolError(f"refusing to save into slot {slot}: not a USER slot")
        self.link.drain()
        self.link.send(frame(SET, CMD_SAVE, bytes([slot])))
        self.link.recv(1.0)
        time.sleep(settle)
        self.link.drain()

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
    # write limits, all in heard units except q_register
    bands: int = 10                        # the DAC always keeps this many; shorter EQs are padded with 0 dB peaks
    freq_range: tuple[int, int] = (20, 20000)
    gain_range: tuple[float, float] = (-12.0, 12.0)
    q_register_range: tuple[float, float] = (0.1, 10.0)
    preamp_range: tuple[float, float] = (-12.0, 0.0)
    preamp_step: float = 0.1               # Melody keeps whole dB only
    write_types: tuple[str, ...] = ("PK", "LS", "HS")
    after_select: float = 0.3
    after_save: float = 0.8


def _s16(hi: int, lo: int) -> int:
    v = (hi << 8) | lo
    return v - 0x10000 if v & 0x8000 else v


def read_peq(s: FiioSession, spec: PeqSpec, slot: int | None = None) -> dict:
    """The active preset as the device stores it, plus the bank as heard (Bank).

    `slot`: the active slot when already known (from find_active_slot); otherwise the DAC is asked.
    """
    found = slot is not None
    if slot is None:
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
    # SnowSky: after a replug the slot query can answer a boot value (00 = the first stock preset) while a USER
    # slot plays, and on older firmware the answer drifts after band reads. Neither can be told apart from a
    # real stock preset without selecting USER slots, which find_active_slot does on request.
    after = slot if found else s.get(CMD_SLOT)[0]
    uncertain = not found and slot not in spec.user_slots and slot != spec.bypass_slot
    known = slot in spec.user_slots            # the preamp law is measured on USER slots only
    return {
        "slot": slot,
        "slot_name": spec.slots.get(slot, f"slot {slot}"),
        "slot_label": names.get(slot) or None,
        "eq_off": slot == spec.bypass_slot,
        "slot_uncertain": uncertain,
        "slot_drifted": after != slot,
        "preamp_register_db": pre,
        "preamp_db": round(pre - spec.preamp_offset_db, 1) if known else None,
        "bands": raw,
        "names": {spec.slots.get(u, str(u)): n for u, n in names.items()},
        "bank": Bank(round(pre - spec.preamp_offset_db, 1) if known else None, bands),
    }


# ---------------------------------------------------------------- PEQ write (one USER slot)

@dataclass(frozen=True)
class Regs:
    idx: int
    gain_t: int        # tenths of a dB, signed
    freq: int
    q_h: int           # hundredths
    type: int


def _pair(v: int) -> bytes:
    v &= 0xFFFF
    return bytes([v >> 8, v & 0xFF])


def compile_bank(bank: Bank, spec: PeqSpec) -> tuple[int, list[Regs]]:
    """Heard values -> (preamp register in tenths, padded band registers). Raises ValueError naming the problem."""
    errs = []
    if len(bank.bands) > spec.bands:
        errs.append(f"{len(bank.bands)} filters; this DAC has {spec.bands} bands")
    pre = bank.preamp_db if bank.preamp_db is not None else 0.0
    lo, hi = spec.preamp_range
    if not lo <= pre <= hi:
        errs.append(f"preamp {pre:+.1f} dB outside {lo:+.0f}..{hi:+.0f} dB")
    if abs(pre / spec.preamp_step - round(pre / spec.preamp_step)) > 1e-6:
        errs.append(f"preamp {pre:+.2f} dB is not a multiple of {spec.preamp_step:g} dB")
    regs = []
    for i, b in enumerate(bank.bands[:spec.bands]):
        n = i + 1
        if b.type not in spec.write_types:
            errs.append(f"filter {n}: type {b.type} not writable here ({', '.join(spec.write_types)})")
            continue
        if not spec.freq_range[0] <= b.freq_hz <= spec.freq_range[1]:
            errs.append(f"filter {n}: {b.freq_hz} Hz outside {spec.freq_range[0]}..{spec.freq_range[1]} Hz")
        if not spec.gain_range[0] <= b.gain_db <= spec.gain_range[1]:
            errs.append(f"filter {n}: {b.gain_db:+.1f} dB outside {spec.gain_range[0]:+.0f}..{spec.gain_range[1]:+.0f} dB")
        q_reg = b.q * spec.shelf_q_scale if b.type in ("LS", "HS") else b.q
        if not spec.q_register_range[0] <= round(q_reg, 2) <= spec.q_register_range[1]:
            qmax = spec.q_register_range[1] / (spec.shelf_q_scale if b.type in ("LS", "HS") else 1)
            errs.append(f"filter {n}: Q {b.q:g} outside {spec.q_register_range[0]:g}..{qmax:.2f}")
        regs.append(Regs(i, round(b.gain_db * 10), b.freq_hz, round(q_reg * 100), FILTER_TYPES.index(b.type)))
    if errs:
        raise ValueError("; ".join(errs))
    for i in range(len(regs), spec.bands):              # neutral tail, as FiiO's web tool pads
        regs.append(Regs(i, 0, 100, 100, 0))
    return round((pre + spec.preamp_offset_db) * 10), regs


def read_registers(s: FiioSession) -> tuple[int, list[Regs]]:
    pre = s.get(CMD_PREAMP)
    count = s.get(CMD_COUNT)[0]
    regs = []
    for i in range(count):
        d = s.get(CMD_BAND, bytes([i]))
        regs.append(Regs(d[0], _s16(d[1], d[2]), (d[3] << 8) | d[4], (d[5] << 8) | d[6], d[7]))
    return _s16(pre[0], pre[1]), regs


def regs_to_bank(pre_t: int, regs: list[Regs], spec: PeqSpec) -> Bank:
    bands = []
    for r in regs:
        t = FILTER_TYPES[r.type] if r.type < len(FILTER_TYPES) else "PK"
        q = r.q_h / 100 / (spec.shelf_q_scale if t in ("LS", "HS") else 1)
        bands.append(Band(t, r.freq, r.gain_t / 10, round(q, 2)))
    return Bank(round(pre_t / 10 - spec.preamp_offset_db, 1), bands)


def _same(a: Regs, b: Regs) -> bool:
    # the DAC reads Q back a hair off (Melody 300 -> 301): allow 1 + q/250 hundredths, as contour does
    return (a.idx, a.gain_t, a.freq, a.type) == (b.idx, b.gain_t, b.freq, b.type) and abs(a.q_h - b.q_h) <= 1 + a.q_h / 250


def write_bank(s: FiioSession, spec: PeqSpec, slot: int, pre_t: int, regs: list[Regs],
               on_backup: Callable[[int, list[Regs]], None], say: Callable[[str], None] = lambda m: None) -> tuple[int, list[Regs]]:
    """Select `slot`, back it up, write preamp + count + every band, SAVE, then read it all back and compare."""
    if slot not in spec.user_slots:
        raise ProtocolError(f"refusing to write slot {slot}: not a USER slot")
    if len(regs) != spec.bands:
        raise ProtocolError("internal: band list not padded")
    say(f"selecting slot {slot}")
    if s.set(CMD_SLOT, bytes([slot])) != bytes([slot]):
        raise ProtocolError("slot select not echoed")
    time.sleep(spec.after_select)
    if (now := s.get(CMD_SLOT)[0]) != slot:      # the slot query is right straight after a select
        raise ProtocolError(f"DAC reports slot {now} after selecting {slot}; nothing written")
    say("backing up the slot")
    on_backup(*read_registers(s))
    say("writing preamp, band count and bands")
    for cmd, data in [(CMD_PREAMP, _pair(pre_t)), (CMD_COUNT, bytes([spec.bands]))]:
        if s.set(cmd, data) != data:
            raise ProtocolError(f"write {cmd:#04x} not echoed as sent; slot {slot} is half written, re-import the backup")
    time.sleep(0.1)
    for r in regs:
        data = bytes([r.idx]) + _pair(r.gain_t) + _pair(r.freq) + _pair(r.q_h) + bytes([r.type])
        if s.set(CMD_BAND, data) != data:
            raise ProtocolError(f"band {r.idx + 1} not echoed as sent; slot {slot} is half written, re-import the backup")
    time.sleep(0.1)
    say("saving")
    s.save_bank(slot, spec.user_slots, spec.after_save)
    if (now := s.get(CMD_SLOT)[0]) != slot:      # ...and straight after a SAVE
        raise ProtocolError(f"DAC reports slot {now} after SAVE into {slot}; check with daccmd peq")
    back_pre, back = read_registers(s)
    if back_pre != pre_t or len(back) != len(regs) or not all(_same(a, b) for a, b in zip(regs, back)):
        raise ProtocolError("read-back after SAVE differs from what was written; check with daccmd peq")
    return back_pre, back


def _same_bank(a: tuple[int, list[Regs]], b: tuple[int, list[Regs]]) -> bool:
    return a[0] == b[0] and len(a[1]) == len(b[1]) and all(_same(x, y) for x, y in zip(a[1], b[1]))


def find_active_slot(s: FiioSession, spec: PeqSpec, say: Callable[[str], None] = lambda m: None) -> tuple[int, str]:
    """Which slot is really playing, when the DAC's own answer can't be trusted.

    A reported USER slot is trusted. Otherwise the playing bank is read, then USER1..n are selected one by
    one (each select confirmed straight after it) and read; the first identical bank is the slot and stays
    selected, so the sound ends up as it was. With no match the reported slot is selected again.
    Audible: the EQ switches while it scans. Returns (slot, how it was decided).
    """
    reported = s.get(CMD_SLOT)[0]
    if reported in spec.user_slots or reported == spec.bypass_slot:     # the stale answers seen are 00 and 09
        return reported, f"DAC reports {spec.slots.get(reported, reported)}, trusted"
    say(f"DAC reports {spec.slots.get(reported, f'slot {reported}')}; reading the playing bank")
    playing = read_registers(s)
    for u in spec.user_slots:
        name = spec.slots.get(u, str(u))
        say(f"trying {name}")
        if s.set(CMD_SLOT, bytes([u])) != bytes([u]):
            raise ProtocolError(f"select {name} not echoed; the DAC is on an unknown slot, pick one with daccmd set")
        time.sleep(spec.after_select)
        if (now := s.get(CMD_SLOT)[0]) != u:
            raise ProtocolError(f"DAC reports slot {now} after selecting {name}; pick a slot with daccmd set")
        if _same_bank(read_registers(s), playing):
            return u, f"bank matches {name} (DAC had reported {spec.slots.get(reported, reported)})"
    say(f"no USER slot matches; selecting {spec.slots.get(reported, reported)} again")
    if s.set(CMD_SLOT, bytes([reported])) != bytes([reported]):
        raise ProtocolError(f"re-select of slot {reported} not echoed; pick a slot with daccmd set")
    time.sleep(spec.after_select)
    return reported, f"no USER slot holds the playing bank, so {spec.slots.get(reported, reported)} is right"
