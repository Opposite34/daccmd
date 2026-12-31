# SPDX-License-Identifier: Apache-2.0
"""Device-independent PEQ model: Equalizer APO / AutoEQ text export and an ASCII response plot."""

from __future__ import annotations

import cmath
import math
from dataclasses import dataclass

# Our type names -> Equalizer APO / AutoEQ ParametricEQ.txt filter names.
APO_TYPES = {"PK": "PK", "LS": "LSC", "HS": "HSC", "LP": "LPQ", "HP": "HPQ", "BP": "BP", "AP": "AP"}


@dataclass
class Band:
    type: str          # PK LS HS LP HP BP AP
    freq_hz: int
    gain_db: float
    q: float           # as heard: shelf Q already converted from the device register

    @property
    def active(self) -> bool:
        return self.freq_hz > 0


@dataclass
class Bank:
    preamp_db: float | None   # as heard, None when the device's preamp law is unknown for this slot
    bands: list[Band]


def to_apo_text(bank: Bank, title: str | None = None) -> str:
    lines = [f"# {title}"] if title else []
    lines.append(f"Preamp: {bank.preamp_db if bank.preamp_db is not None else 0.0:.1f} dB")
    for i, b in enumerate(bank.bands, 1):
        state = "ON" if b.active else "OFF"
        lines.append(f"Filter {i}: {state} {APO_TYPES.get(b.type, b.type)} Fc {b.freq_hz} Hz Gain {b.gain_db:.1f} dB Q {b.q:.2f}")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- response (RBJ Audio EQ Cookbook)

def biquad(b: Band, fs: float) -> tuple[tuple[float, float, float], tuple[float, float, float]]:
    A = 10 ** (b.gain_db / 40)
    w0 = 2 * math.pi * min(b.freq_hz, fs * 0.499) / fs
    cw, sw = math.cos(w0), math.sin(w0)
    alpha = sw / (2 * max(b.q, 1e-3))
    sa = 2 * math.sqrt(A) * alpha
    t = b.type
    if t == "PK":
        return (1 + alpha * A, -2 * cw, 1 - alpha * A), (1 + alpha / A, -2 * cw, 1 - alpha / A)
    if t == "LS":
        return ((A * ((A + 1) - (A - 1) * cw + sa), 2 * A * ((A - 1) - (A + 1) * cw), A * ((A + 1) - (A - 1) * cw - sa)),
                ((A + 1) + (A - 1) * cw + sa, -2 * ((A - 1) + (A + 1) * cw), (A + 1) + (A - 1) * cw - sa))
    if t == "HS":
        return ((A * ((A + 1) + (A - 1) * cw + sa), -2 * A * ((A - 1) + (A + 1) * cw), A * ((A + 1) + (A - 1) * cw - sa)),
                ((A + 1) - (A - 1) * cw + sa, 2 * ((A - 1) - (A + 1) * cw), (A + 1) - (A - 1) * cw - sa))
    a = (1 + alpha, -2 * cw, 1 - alpha)
    if t == "LP":
        return ((1 - cw) / 2, 1 - cw, (1 - cw) / 2), a
    if t == "HP":
        return ((1 + cw) / 2, -(1 + cw), (1 + cw) / 2), a
    if t == "BP":
        return (alpha, 0.0, -alpha), a
    if t == "AP":
        return (1 - alpha, -2 * cw, 1 + alpha), a
    return (1.0, 0.0, 0.0), (1.0, 0.0, 0.0)


def response_db(bank: Bank, freqs: list[float], fs: float = 48000.0) -> list[float]:
    coeffs = [biquad(b, fs) for b in bank.bands if b.active]
    out = []
    for f in freqs:
        z1 = cmath.exp(-2j * math.pi * f / fs)
        z2 = z1 * z1
        h = 1 + 0j
        for (b0, b1, b2), (a0, a1, a2) in coeffs:
            h *= (b0 + b1 * z1 + b2 * z2) / (a0 + a1 * z1 + a2 * z2)
        out.append(20 * math.log10(max(abs(h), 1e-12)))
    return out


def log_freqs(n: int, lo: float = 20.0, hi: float = 20000.0) -> list[float]:
    return [lo * (hi / lo) ** (i / (n - 1)) for i in range(n)]


def ascii_plot(bank: Bank, width: int = 72, height: int = 17, fs: float = 48000.0) -> str:
    """The summed band response (preamp excluded) from 20 Hz to 20 kHz on a log axis."""
    freqs = log_freqs(width)
    ys = response_db(bank, freqs, fs)
    top = max(6.0, math.ceil(max(ys) / 3) * 3)
    bot = min(-6.0, math.floor(min(ys) / 3) * 3)
    def row(v: float) -> int:
        return round((top - v) / (top - bot) * (height - 1))
    grid = [[" "] * width for _ in range(height)]
    zero = row(0.0)
    for x in range(width):
        grid[zero][x] = "-"
    prev = None
    for x, v in enumerate(ys):
        r = row(v)
        lo, hi = (r, r) if prev is None else (min(r, prev), max(r, prev))
        for rr in range(lo, hi + 1):       # join steep slopes so the curve stays continuous
            grid[rr][x] = "*" if rr == r else "|"
        prev = r
    lines = []
    for r in range(height):
        v = top - r * (top - bot) / (height - 1)
        if r == zero:
            label = "0.0 dB"
        elif r in (0, height - 1) or (r % 4 == 0 and abs(r - zero) > 1):
            label = f"{v:+5.1f} dB"
        else:
            label = ""
        lines.append(f"{label:>9} |{''.join(grid[r])}")
    axis = [" "] * width
    for f, text in [(20, "20"), (50, "50"), (100, "100"), (200, "200"), (500, "500"), (1000, "1k"),
                    (2000, "2k"), (5000, "5k"), (10000, "10k"), (20000, "20k")]:
        x = round(math.log(f / 20) / math.log(1000) * (width - 1))
        x = min(x, width - len(text))
        for i, ch in enumerate(text):
            axis[x + i] = ch
    lines.append(f"{'':>9} +{'-' * width}")
    lines.append(f"{'Hz':>9}  {''.join(axis)}")
    return "\n".join(lines)
