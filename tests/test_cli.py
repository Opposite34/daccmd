# SPDX-License-Identifier: Apache-2.0
"""Tests against a simulated Melody: no hardware is touched."""

import contextlib
import io
import json
import unittest
from unittest import mock

from daccmd import cli, devices
from daccmd.fiio import NEVER_SET, crc8_maxim, frame
from daccmd.hidraw import HidNode

NODE = HidNode("/dev/hidraw4", 0x2972, 0x0126, "FIIO SNOWSKY Melody", "usb-0000:00:14.0-2/input0")


class FakeMelody:
    """Register file shaped like the values read off a real unit on 2026-12-31."""

    def __init__(self):
        self.regs = {0x01: [120], 0x02: [15], 0x03: [0], 0x04: [1], 0x05: [0], 0x06: [1], 0x07: [0, 0],
                     0x08: [0], 0x09: [2], 0x0B: [1, 3, 0], 0x0C: [0], 0x0D: [0], 0x0E: [5], 0x0F: [2],
                     0x10: [0], 0x11: [0], 0x12: [0], 0x18: [10], 0x20: [1], 0x32: [0]}
        # one bank per slot: preamp register bytes + 10 band register rows
        def bank(pre, gain_t, freq):
            rows = {i: [i, *((gain_t & 0xFFFF).to_bytes(2, "big")), *freq.to_bytes(2, "big"), 0x00, 0x64, 0] for i in range(10)}
            return {"pre": list((pre & 0xFFFF).to_bytes(2, "big")), "bands": rows}
        self.banks = {u: bank(80, -30, 1000) for u in (160, 161, 162)}
        self.banks[160]["bands"][0] = [0, 0x00, 0x28, 0x00, 0x64, 0x00, 0x63, 1]   # LS +4.0 dB 100 Hz, Q reg 0.99 (0.70 heard)
        self.banks[160]["bands"][9] = [9, 0, 0, 0, 0, 0, 0, 0]                     # unused band
        self.banks[161] = bank(60, 25, 2000)                                        # PK +2.5 dB 2 kHz
        self.banks[162] = bank(70, -10, 500)
        for st in range(7):
            self.banks[st] = bank(80, 10 * (st + 1), 3000)                           # stock presets
        self.banks[240] = bank(0, 0, 0)
        self.active = 160
        self.stale_slot = None        # set to mimic a cold plug: 0x16 answers this until the next select
        self.names = {0xA0: b"FD15", 0xA1: b"FF5", 0xA2: b""}
        self.sets: list[tuple[int, bytes]] = []
        self.saved: dict = {}
        self.q_drift = True
        self.clamp_gain = None        # tenths: simulate a DAC that refuses deeper cuts
        self.out: list[bytes] = []
        self.seq = 0

    @property
    def bands(self):
        return self.banks[self.active]["bands"]

    def _reply(self, hdr, cmd, data):
        body = bytes([hdr[0], hdr[1], 0, self.seq & 0xFF, cmd, len(data)]) + bytes(data)
        self.seq += 1
        r = body + bytes([crc8_maxim(body), 0xEE]) + b"\xe9\x00\x2b"   # stale bytes, as on the wire
        self.out.append(r + bytes(63 - len(r)))

    def handle(self, pkt: bytes):
        assert pkt[-1] == 0xEE or 0xEE in pkt
        n = pkt[5]
        assert pkt[6 + n] == crc8_maxim(pkt[:6 + n]), "bad CRC"
        cmd, data = pkt[4], pkt[6:6 + n]
        if pkt[:2] == b"\xbb\x0b":
            if cmd == 0x15:
                self._reply((0xBB, 0x0B), cmd, self.bands[data[0]])
            elif cmd == 0x16:
                self._reply((0xBB, 0x0B), cmd, [self.active if self.stale_slot is None else self.stale_slot])
            elif cmd == 0x17:
                self._reply((0xBB, 0x0B), cmd, self.banks[self.active]["pre"])
            elif cmd == 0x30:                          # LEN 9: slot + 8-byte NUL padded field
                n = self.names.get(data[0])
                self._reply((0xBB, 0x0B), cmd, [data[0]] + list((n or b"").ljust(8, b"\0")) if n is not None else [0] * 9)
            elif cmd in self.regs:
                self._reply((0xBB, 0x0B), cmd, self.regs[cmd])
            else:
                self.out.append(b"\x00\xee" + bytes(61))
        elif pkt[:2] == b"\xaa\x0a" and cmd == 0x30:
            assert len(data) == 9 and data[0] in self.names, "rename must send the full 8-byte field"
            self.sets.append((cmd, bytes(data)))
            self.names[data[0]] = bytes(data[1:]).rstrip(b"\0").upper()
            self._reply((0xAA, 0x0A), cmd, [data[0]] + list(self.names[data[0]].ljust(8, b"\0")))
        elif pkt[:2] == b"\xaa\x0a" and cmd == 0x19:          # SAVE: SnowSky answers 00 EE, no echo
            assert data[0] in (160, 161, 162)
            self.sets.append((cmd, bytes(data)))
            self.saved[data[0]] = (list(self.banks[self.active]["pre"]), {k: list(v) for k, v in self.bands.items()})
            self.out.append(b"\x00\xee" + bytes(61))
        elif pkt[:2] == b"\xaa\x0a" and cmd == 0x15:
            self.sets.append((cmd, bytes(data)))
            stored = list(data)
            if self.q_drift and stored[6] == 0x2c:              # 300 -> 301, as the real Melody reads back
                stored[6] += 1
            if self.clamp_gain is not None:
                g = (stored[1] << 8 | stored[2])
                if g & 0x8000 and (0x10000 - g) > self.clamp_gain:
                    stored[1:3] = list(((0x10000 - self.clamp_gain) & 0xFFFF).to_bytes(2, "big"))
            self.bands[data[0]] = stored
            self._reply((0xAA, 0x0A), cmd, data)
        elif pkt[:2] == b"\xaa\x0a" and cmd in (0x16, 0x17):
            self.sets.append((cmd, bytes(data)))
            if cmd == 0x16:
                assert data[0] in self.banks
                self.active, self.stale_slot = data[0], None
            else:
                self.banks[self.active]["pre"] = list(data)
            self._reply((0xAA, 0x0A), cmd, data)
        elif pkt[:2] == b"\xaa\x0a":
            assert cmd not in NEVER_SET
            self.sets.append((cmd, bytes(data)))
            if cmd == 0x0C and data[0] != self.regs[0x0C][0]:     # the unit rescales the volume number
                self.regs[0x02] = [self.regs[0x02][0] * 2 if data[0] else self.regs[0x02][0] // 2]
            self.regs[cmd] = list(data)
            self._reply((0xAA, 0x0A), cmd, data)


class FakeLink:
    def __init__(self, dev: FakeMelody):
        self.dev = dev

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass

    def close(self):
        pass

    def drain(self):
        self.dev.out.clear()

    def send(self, payload):
        self.dev.handle(payload)

    def recv(self, timeout):
        return self.dev.out.pop(0) if self.dev.out else None


class Base(unittest.TestCase):
    def setUp(self):
        self.dev = FakeMelody()
        patches = [
            mock.patch.object(devices, "enumerate_hidraw", return_value=[NODE]),
            mock.patch.object(cli, "HidrawLink", lambda path, rid: FakeLink(self.dev)),
            mock.patch("daccmd.fiio.time.sleep"),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = cli.main(list(argv))
            except SystemExit as e:
                rc = e.code if isinstance(e.code, int) else (print(e.code, file=err) or 2)
        return rc, out.getvalue(), err.getvalue()

class CliTest(Base):
    def test_frame_matches_capture(self):
        # contour bench log, setting-volume: TX aa 0a 00 00 02 01 3b 29 ee
        self.assertEqual(frame((0xAA, 0x0A), 0x02, b"\x3b").hex(" "), "aa 0a 00 00 02 01 3b 29 ee")
        self.assertEqual(frame((0xBB, 0x0B), 0x02).hex(" "), "bb 0b 00 00 02 00 1e ee")

    def test_status(self):
        rc, out, _ = self.run_cli("status")
        self.assertEqual(rc, 0)
        self.assertIn("melody  SNOWSKY Melody", out)
        self.assertIn("firmware=1.3.0", out)
        self.assertIn("sample-rate=48 kHz", out)
        for line in ["volume ", "15/60", "filter ", "min-fast", "gain ", "low", "output ", "class-ab",
                     "eq ", "user1", "uac ", "uac2"]:
            self.assertIn(line, out)
        self.assertRegex(out, r"uac\s+uac2\s+ro")
        self.assertRegex(out, r"volume\s+15/60\s+rw\s+0\.\.60")

    def test_status_json(self):
        rc, out, _ = self.run_cli("status", "--json", "--all")
        d = json.loads(out)[0]
        self.assertEqual(d["settings"]["volume"], 15)
        self.assertEqual(d["raw"]["0x01"], "78")
        self.assertIn("filter", d["writable"])
        self.assertNotIn("uac", d["writable"])

    def test_set_volume_absolute_relative(self):
        rc, out, _ = self.run_cli("set", "melody", "volume", "20")
        self.assertEqual((rc, out.strip()), (0, "melody volume: 15 -> 20"))
        rc, out, _ = self.run_cli("set", "volume", "-5")       # dac-id optional with one DAC
        self.assertEqual((rc, out.strip()), (0, "melody volume: 20 -> 15"))
        self.assertEqual(self.dev.sets, [(0x02, b"\x14"), (0x02, b"\x0f")])

    def test_volume_top_follows_steps(self):
        rc, _, err = self.run_cli("set", "melody", "volume", "61")
        self.assertNotEqual(rc, 0)
        self.assertIn("outside 0..60", err)
        rc, out, _ = self.run_cli("set", "melody", "steps", "120")
        self.assertIn("volume-steps: 60 -> 120", out)
        self.assertIn("volume: now 30/120", out)
        rc, out, _ = self.run_cli("set", "melody", "volume", "100")
        self.assertEqual(rc, 0)

    def test_choices_and_aliases(self):
        self.run_cli("set", "melody", "filter", "nos")
        self.run_cli("set", "melody", "class", "h")
        self.run_cli("set", "melody", "gain", "high")
        self.run_cli("set", "melody", "eq", "off")
        self.run_cli("set", "melody", "dre", "on")
        self.assertEqual(self.dev.sets, [(0x03, b"\x04"), (0x05, b"\x01"), (0x04, b"\x00"), (0x16, b"\xf0"), (0x32, b"\x01")])

    def test_balance(self):
        self.run_cli("set", "melody", "balance", "L3")
        self.run_cli("set", "melody", "balance", "R2")
        rc, out, _ = self.run_cli("get", "melody", "balance")
        self.assertEqual(out.strip(), "R2")
        self.assertEqual(self.dev.sets, [(0x07, b"\x00\x03"), (0x07, b"\x02\x00")])
        rc, _, err = self.run_cli("set", "melody", "balance", "L13")
        self.assertNotEqual(rc, 0)

    def test_refusals_send_nothing(self):
        for argv in [("set", "melody", "uac", "uac1"), ("set", "melody", "brightness", "3"),
                     ("set", "melody", "filter", "bogus"), ("set", "melody", "nope", "1"),
                     ("set", "melody", "gain", "low")]:           # unchanged: no write either
            self.run_cli(*argv)
        self.assertEqual(self.dev.sets, [])

    def test_unknown_dac(self):
        rc, _, err = self.run_cli("set", "ka15", "volume", "3")
        self.assertEqual(rc, 1)
        self.assertIn("connected: melody", err)

    def test_peq(self):
        rc, out, _ = self.run_cli("peq", "melody")
        self.assertIn('preset user1 "FD15" (slot 160)', out)
        self.assertIn("preamp -4.0 dB (register +8.0)", out)       # Melody: register = heard + 12 dB
        self.assertIn("names: user1=FD15  user2=FF5  user3=(empty)", out)
        self.assertIn("LS    100 Hz   +4.0 dB  Q 0.70", out)       # shelf Q register 0.99 / sqrt2
        self.assertIn("PK   1000 Hz   -3.0 dB  Q 1.00", out)
        self.assertIn("(off)", out)
        self.assertEqual(sum(1 for l in out.splitlines() if l.strip()[:2].strip().isdigit()), 10)
        self.assertIn("peak +4.0 dB", out)

    def test_peq_export(self):
        import tempfile, os
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "eq.txt")
            rc, out, _ = self.run_cli("peq", "melody", "--export", path)
            self.assertEqual(rc, 0)
            with open(path) as f:
                text = f.read()
        lines = text.splitlines()
        self.assertTrue(lines[0].startswith("# daccmd export: SNOWSKY Melody"))
        self.assertEqual(lines[1], "Preamp: -4.0 dB")
        self.assertEqual(lines[2], "Filter 1: ON LSC Fc 100 Hz Gain 4.0 dB Q 0.70")
        self.assertEqual(lines[3], "Filter 2: ON PK Fc 1000 Hz Gain -3.0 dB Q 1.00")
        self.assertEqual(lines[11], "Filter 10: OFF PK Fc 0 Hz Gain 0.0 dB Q 0.00")
        rc, out, err = self.run_cli("peq", "melody", "-o", "-", "--graph")
        self.assertTrue(out.startswith("# daccmd export"))       # stdout is the file only, pipeable
        self.assertNotIn("*", out)
        self.assertIn("preset user1", err)

    def test_peq_graph(self):
        rc, out, _ = self.run_cli("peq", "melody", "--graph", "--width", "60")
        self.assertEqual(rc, 0)
        self.assertIn("*", out)
        self.assertIn("1k", out)
        self.assertIn("20k", out)
        self.assertIn("preamp not included", out)

    def test_peq_stock_and_off(self):
        self.dev.active = 2
        rc, out, _ = self.run_cli("peq", "melody")
        self.assertIn("preset rock (slot 2)", out)
        self.assertIn("heard level unverified on stock presets", out)
        self.dev.active = 240
        rc, out, _ = self.run_cli("peq", "melody")
        self.assertIn("EQ off", out)
        rc, _, err = self.run_cli("peq", "melody", "--graph")
        self.assertNotEqual(rc, 0)

    def test_names_in_status(self):
        rc, out, _ = self.run_cli("status")
        self.assertRegex(out, r"eq\s+user1 \(FD15\)\s+rw")
        self.assertRegex(out, r"user1-name\s+FD15\s+rw\s+A-Z 0-9, 1\.\.8 chars")
        self.assertRegex(out, r"user3-name\s+\(empty\)")

    def test_rename(self):
        rc, out, _ = self.run_cli("set", "melody", "user2-name", "hd650")
        self.assertEqual((rc, out.strip()), (0, "melody user2-name: FF5 -> HD650"))
        self.assertEqual(self.dev.sets, [(0x30, b"\xa1HD650\0\0\0")])
        rc, out, _ = self.run_cli("get", "melody", "user2-name")
        self.assertEqual(out.strip(), "HD650")

    def test_rename_refusals_send_nothing(self):
        for bad in ["TOOLONGNAME", "AB-C", "a b", "", "ÉCLAIR"]:
            rc, _, err = self.run_cli("set", "melody", "user1-name", bad)
            self.assertNotEqual(rc, 0, bad)
        self.run_cli("set", "melody", "user1-name", "fd15")          # unchanged
        self.assertEqual(self.dev.sets, [])

    def test_plain_set_never_sends_name_command(self):
        from daccmd.fiio import FiioSession, ProtocolError
        s = FiioSession(FakeLink(self.dev))
        with self.assertRaises(ProtocolError):
            s.set(0x30, b"\xa0ABC")
        with self.assertRaises(ProtocolError):
            s.set_slot_name(0x00, "ABC", [160, 161, 162], 8)          # not a USER slot
        self.assertEqual(self.dev.sets, [])


AUTOEQ = """# AutoEQ-style file
Preamp: -6.2 dB
Filter 1: ON LSC Fc 105 Hz Gain 5.5 dB Q 0.71
Filter 2: ON PK Fc 160 Hz Gain -2.4 dB Q 0.53
Filter 3: OFF PK Fc 999 Hz Gain 9.0 dB Q 1.00
Filter 4: ON PK Fc 3000 Hz Gain 3.1 dB Q 3.00
Filter 5: ON HSC Fc 10000 Hz Gain -4.0 dB Q 0.71
"""


class ImportTest(Base):
    def setUp(self):
        super().setUp()
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        p = mock.patch.dict("os.environ", {"XDG_STATE_HOME": self.tmp.name})
        p.start()
        self.addCleanup(p.stop)
        self.eq = self.write("eq.txt", AUTOEQ)

    def write(self, name, text):
        import os
        path = os.path.join(self.tmp.name, name)
        with open(path, "w") as f:
            f.write(text)
        return path

    def test_parse(self):
        from daccmd.peq import parse_apo
        bank, warn = parse_apo(AUTOEQ)
        self.assertEqual(bank.preamp_db, -6.2)
        self.assertEqual([b.type for b in bank.bands], ["LS", "PK", "PK", "HS"])   # OFF dropped
        self.assertEqual((bank.bands[0].freq_hz, bank.bands[0].gain_db, bank.bands[0].q), (105, 5.5, 0.71))
        with self.assertRaises(ValueError):
            parse_apo("Filter 1: ON NO Fc 100 Hz Q 1")
        with self.assertRaises(ValueError):
            parse_apo("Preamp: -3 dB\n")

    def test_round_down(self):
        from daccmd.peq import Band, Bank, auto_preamp, round_down
        self.assertEqual(round_down(-6.2, 1.0), -7.0)
        self.assertEqual(round_down(-6.0, 1.0), -6.0)
        self.assertEqual(round_down(-3.2, 0.1), -3.2)
        self.assertEqual(round_down(-3.25, 0.1), -3.3)
        self.assertEqual(auto_preamp(Bank(0, [Band("PK", 1000, 3.2, 1.0)]), 1.0, -24), -4.0)
        self.assertEqual(auto_preamp(Bank(0, [Band("PK", 1000, 3.2, 1.0)]), 0.1, -24), -3.2)
        self.assertEqual(auto_preamp(Bank(0, [Band("PK", 1000, -3.0, 1.0)]), 1.0, -24), 0.0)
        self.assertEqual(auto_preamp(Bank(0, [Band("PK", 1000, 12.0, 0.3)] * 4), 1.0, -24), -24.0)

    def test_dry_run_writes_nothing(self):
        rc, out, _ = self.run_cli("peq", "melody", "--import", self.eq, "--slot", "user2", "--dry-run", "--graph")
        self.assertEqual(rc, 0)
        self.assertIn("preamp -7 dB (from the file, rounded down to the DAC's 1 dB step)", out)
        self.assertIn("5..10  0 dB peaks (padding)", out)
        self.assertIn("dry run: nothing written", out)
        self.assertEqual(self.dev.sets, [])

    def test_import_writes_saves_verifies(self):
        rc, out, err = self.run_cli("peq", "melody", "--import", self.eq, "--slot", "user2")
        self.assertEqual(rc, 0, err)
        cmds = [c for c, _ in self.dev.sets]
        self.assertEqual(cmds, [0x16, 0x17, 0x18] + [0x15] * 10 + [0x19])
        self.assertEqual(self.dev.sets[0], (0x16, b"\xa1"))
        self.assertEqual(self.dev.sets[1], (0x17, (50).to_bytes(2, "big")))          # -7 heard + 12 = +5.0 dB register
        self.assertEqual(self.dev.sets[3], (0x15, bytes([0, 0, 55, 0, 105, 0, 100, 1])))  # LS Q 0.71 * sqrt2 = 1.00
        self.assertEqual(self.dev.sets[4], (0x15, bytes([1, 0xFF, 0xE8, 0, 160, 0, 53, 0])))
        self.assertEqual(self.dev.sets[-2], (0x15, bytes([9, 0, 0, 0, 100, 0, 100, 0])))   # padding
        self.assertEqual(self.dev.sets[-1], (0x19, b"\xa1"))
        self.assertIn("written, saved and read back", out)
        backup = next(l.split(": ", 1)[1] for l in out.splitlines() if "backup of user2" in l)
        with open(backup) as f:
            text = f.read()
        self.assertIn('daccmd backup: SNOWSKY Melody, user2 "FF5"', text)
        self.assertIn("Preamp: -6.0 dB\nFilter 1: ON PK Fc 2000 Hz Gain 2.5 dB Q 1.00", text)   # USER2 before the import
        self.assertIn(f"undo: daccmd peq melody --import {backup} --slot user2", out)

    def test_auto_preamp_and_explicit(self):
        rc, out, _ = self.run_cli("peq", "melody", "-i", self.eq, "--slot", "user1", "--auto-preamp", "-n")
        self.assertRegex(out, r"preamp -\d+ dB \(auto: peak \+\d+\.\d dB at \d+ Hz\)")
        rc, out, _ = self.run_cli("peq", "melody", "-i", self.eq, "--slot", "user1", "--preamp", "-2.5", "-n")
        self.assertIn("preamp -3 dB (from --preamp, rounded down", out)
        self.assertIn("can clip", out)

    def test_import_with_name(self):
        rc, out, err = self.run_cli("peq", "melody", "-i", self.eq, "--slot", "user3", "--name", "ie600")
        self.assertEqual(rc, 0, err)
        self.assertIn("renamed (empty) -> IE600", out)
        self.assertEqual(self.dev.names[0xA2], b"IE600")

    def test_refusals(self):
        for argv in [("peq", "melody", "-i", self.eq),                              # no slot
                     ("peq", "melody", "-i", self.eq, "--slot", "rock"),            # stock preset
                     ("peq", "melody", "-i", self.eq, "--slot", "off"),
                     ("peq", "melody", "-i", self.eq, "--slot", "user1", "--name", "BAD-NAME"),
                     ("peq", "melody", "-i", self.eq, "--slot", "user1", "--preamp", "3"),
                     ("peq", "melody", "-i", self.write("big.txt", "\n".join(f"Filter {i}: ON PK Fc {100 * i} Hz Gain 1 dB Q 1" for i in range(1, 12))), "--slot", "user1"),
                     ("peq", "melody", "-i", self.write("deep.txt", "Filter 1: ON PK Fc 100 Hz Gain -30 dB Q 1"), "--slot", "user1"),
                     ("peq", "melody", "-i", self.write("lp.txt", "Filter 1: ON LPQ Fc 100 Hz Q 0.7"), "--slot", "user1"),
                     ("peq", "melody", "--slot", "user1")]:                         # --slot without --import
            rc, _, err = self.run_cli(*argv)
            self.assertNotEqual(rc, 0, argv)
        self.assertEqual(self.dev.sets, [])

    def test_readback_mismatch_is_an_error(self):
        self.dev.clamp_gain = 20          # the DAC keeps at most -2.0 dB cuts
        rc, _, err = self.run_cli("peq", "melody", "-i", self.eq, "--slot", "user1")
        self.assertNotEqual(rc, 0)
        self.assertIn("read-back after SAVE differs", err)


class FindSlotTest(Base):
    def test_cold_plug_user_slot_found(self):
        self.dev.active, self.dev.stale_slot = 161, 0      # USER2 plays, DAC answers 00 (jazz)
        rc, out, _ = self.run_cli("peq", "melody")
        self.assertIn("preset jazz (slot 0)", out)
        self.assertIn("note: slot may be wrong", out)
        self.assertEqual(self.dev.sets, [])                  # a plain read never selects
        rc, out, err = self.run_cli("peq", "melody", "--find-slot", "--graph")
        self.assertEqual(rc, 0, err)
        self.assertIn('preset user2 "FF5" (slot 161)', out)
        self.assertIn("slot: bank matches user2 (DAC had reported jazz)", out)
        self.assertIn("PK   2000 Hz   +2.5 dB", out)
        self.assertEqual(self.dev.sets, [(0x16, b"\xa0"), (0x16, b"\xa1")])   # stops at the match
        self.assertEqual(self.dev.active, 161)                                  # sound as before
        self.assertIn("trying user1", err)

    def test_real_stock_preset_is_kept(self):
        self.dev.active = 3
        rc, out, err = self.run_cli("peq", "melody", "--find-slot")
        self.assertEqual(rc, 0, err)
        self.assertIn("preset dance (slot 3)", out)
        self.assertIn("no USER slot holds the playing bank, so dance is right", out)
        self.assertEqual([d for _, d in self.dev.sets], [b"\xa0", b"\xa1", b"\xa2", b"\x03"])
        self.assertEqual(self.dev.active, 3)

    def test_reported_user_or_off_is_trusted(self):
        for slot in (162, 240):
            self.dev.active = slot
            rc, out, _ = self.run_cli("peq", "melody", "--find-slot")
            self.assertEqual(rc, 0)
            self.assertNotIn("note:", out)
        self.assertEqual(self.dev.sets, [])

    def test_first_identical_bank_wins(self):
        self.dev.banks[160] = json.loads(json.dumps(self.dev.banks[162]))
        self.dev.banks[160]["bands"] = {int(k): v for k, v in self.dev.banks[160]["bands"].items()}
        self.dev.active, self.dev.stale_slot = 162, 0
        rc, out, _ = self.run_cli("peq", "melody", "--find-slot")
        self.assertIn("bank matches user1", out)          # same sound either way

    def test_find_slot_not_with_import(self):
        rc, _, err = self.run_cli("peq", "melody", "-i", "x.txt", "--slot", "user1", "--find-slot")
        self.assertNotEqual(rc, 0)
        self.assertEqual(self.dev.sets, [])


class ResponseTest(unittest.TestCase):
    def test_rbj_shapes(self):
        from daccmd.peq import Band, Bank, response_db
        pk = Bank(0, [Band("PK", 1000, 6.0, 1.0)])
        self.assertAlmostEqual(response_db(pk, [1000])[0], 6.0, places=2)
        self.assertAlmostEqual(response_db(pk, [20])[0], 0.0, places=1)
        ls = Bank(0, [Band("LS", 100, 4.0, 0.707)])
        lo, hi = response_db(ls, [20, 20000])
        self.assertAlmostEqual(lo, 4.0, delta=0.3)
        self.assertAlmostEqual(hi, 0.0, delta=0.05)
        hs = Bank(0, [Band("HS", 8000, -5.0, 0.707)])
        self.assertAlmostEqual(response_db(hs, [20000])[0], -5.0, delta=0.6)
        off = Bank(0, [Band("PK", 0, 0.0, 0.0)])
        self.assertEqual(response_db(off, [1000]), [0.0])


if __name__ == "__main__":
    unittest.main()
