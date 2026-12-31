# SPDX-License-Identifier: Apache-2.0
"""Supported DACs: how to recognise them and what they expose.

The Melody table is rewritten from Chronosauros/contour (Apache-2.0): DacSettings.kt and
devices/snowsky-melody.json, changed from the original (see NOTICE).
"""

from __future__ import annotations

from dataclasses import dataclass, field

import math

from .fiio import Info, PeqSpec, Setting, _fw, _rate
from .hidraw import HidNode, enumerate_hidraw


@dataclass
class Model:
    slug: str
    name: str
    vid: int
    pid: int
    report_id: int
    settings: list[Setting]
    infos: list[Info]
    attr_aliases: dict[str, str] = field(default_factory=dict)
    peq: PeqSpec | None = None
    unidentified: list[int] = field(default_factory=list)   # answer a GET, meaning unknown

    def setting(self, attr: str) -> Setting | None:
        attr = self.attr_aliases.get(attr.lower(), attr.lower())
        return next((s for s in self.settings if s.attr == attr), None)


MELODY_SLOTS = {0: "jazz", 1: "pop", 2: "rock", 3: "dance", 4: "r&b", 5: "classic", 6: "hip-hop",
                160: "user1", 161: "user2", 162: "user3", 240: "off"}

# Writable = written, echoed, read back and restored on a real Melody (contour bench runs, 2026-10-22/24).
# Read-only = the Melody answers the GET, but no write was ever verified, or a write re-enumerates the DAC.
MELODY = Model(
    slug="melody", name="SNOWSKY Melody", vid=0x2972, pid=0x0126, report_id=7,
    settings=[
        Setting("volume", "Volume", 0x02, "level", True, lo=0, hi=120,
                hi_from=lambda st: 120 if st.get("volume-steps") == 1 else 60,
                note="top is 60 or 120, following volume-steps; +N / -N for relative"),
        Setting("volume-steps", "Volume steps", 0x0C, "choice", True, ["60", "120"],
                note="switching doubles/halves the volume number (same loudness)"),
        Setting("balance", "Channel balance", 0x07, "balance", True, hi=12, nbytes=2),
        Setting("filter", "DAC filter", 0x03, "choice", True,
                ["min-fast", "linear-fast", "min-slow", "linear-slow", "nos"],
                aliases={"minimum-phase-fast": 0, "linear-phase-fast": 1, "minimum-phase-slow": 2,
                         "linear-phase-slow": 3, "non-oversampling": 4},
                note="nos confirmed on hardware; 0-3 follow FiiO Control's list order"),
        Setting("gain", "Gain", 0x04, "choice", True, ["high", "low"]),
        Setting("output", "Amp class", 0x05, "choice", True, ["class-ab", "class-h"],
                aliases={"ab": 0, "h": 1, "classab": 0, "classh": 1}),
        Setting("dre", "DRE", 0x32, "toggle", True, ["off", "on"]),
        Setting("eq", "EQ preset", 0x16, "choice", True, MELODY_SLOTS,
                aliases={"rnb": 4, "r-b": 4, "hiphop": 6, "close": 240, "bypass": 240, "none": 240},
                note="may read jazz after a replug while a USER slot plays: daccmd peq --find-slot"),
        *[Setting(f"user{i}-name", f"USER{i} name", 0x30, "name", True, hi=8, slot=159 + i,
                  note="stored in the DAC; the DAC upper-cases") for i in (1, 2, 3)],
        Setting("mic", "In-line mic", 0x12, "toggle", True, ["off", "on"]),
        Setting("light", "Indicator light", 0x06, "toggle", True, ["off", "on"]),
        Setting("buttons", "Button mode", 0x0D, "choice", True, ["a", "b"]),
        Setting("uac", "USB audio mode", 0x20, "choice", False, ["uac1", "uac2"],
                note="a write re-enumerates the DAC; not sent"),
        Setting("brightness", "Screen brightness", 0x0E, "level", False, lo=1, hi=5),
        Setting("screen-off", "Screen timeout", 0x0F, "choice", False,
                ["15s", "30s", "1min", "2min", "5min", "10min", "30min"], note="labels from FiiO's generic config"),
        Setting("rotation", "Screen rotation", 0x10, "toggle", False, ["off", "on"]),
        Setting("language", "Language", 0x11, "choice", False, ["chinese", "english"],
                note="labels from FiiO's generic config, unconfirmed on Melody"),
    ],
    infos=[Info("firmware", "Firmware", 0x0B, _fw), Info("sample-rate", "Sample rate", 0x09, _rate)],
    attr_aliases={"vol": "volume", "class": "output", "amp": "output", "preset": "eq", "peq": "eq",
                  "steps": "volume-steps", "bal": "balance"},
    peq=PeqSpec(slots=MELODY_SLOTS, user_slots=[160, 161, 162], bypass_slot=240,
                preamp_offset_db=12.0, shelf_q_scale=math.sqrt(2), name_length=8,
                # contour: registers -12..+12 dB proven, so heard -24..0; whole dB only; band gain to -24 as FiiO's web tool;
                # PK/LS/HS are the types FiiO Control offers (LP/HP/BP/AP were written by contour but stay off here)
                gain_range=(-24.0, 12.0), preamp_range=(-24.0, 0.0), preamp_step=1.0),
    unidentified=[0x01, 0x08],
)

MODELS = [MELODY]


@dataclass
class Dac:
    id: str
    model: Model
    node: HidNode


def discover() -> list[Dac]:
    found: list[Dac] = []
    seen: dict[str, int] = {}
    for n in enumerate_hidraw():
        m = next((m for m in MODELS if (m.vid, m.pid) == (n.vid, n.pid)), None)
        if not m:
            continue
        seen[m.slug] = seen.get(m.slug, 0) + 1
        found.append(Dac(m.slug if seen[m.slug] == 1 else f"{m.slug}-{seen[m.slug]}", m, n))
    return found


def resolve(dacs: list[Dac], ident: str) -> Dac:
    """By id (melody, melody-2), by index (0, 1) or by hidraw node (hidraw4, /dev/hidraw4)."""
    for d in dacs:
        if ident in (d.id, d.node.node, d.node.path):
            return d
    if ident.isdigit() and int(ident) < len(dacs):
        return dacs[int(ident)]
    ids = ", ".join(d.id for d in dacs) or "none connected"
    raise LookupError(f"no DAC '{ident}' (connected: {ids})")
