# SPDX-License-Identifier: Apache-2.0
"""daccmd: read and change settings on USB DACs from the command line."""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import sys
import time
from pathlib import Path

from . import __version__
from .devices import Dac, discover, resolve
from .fiio import (CMD_NAME, FiioSession, ProtocolError, compile_bank, find_active_slot, read_peq, regs_to_bank,
                   write_bank)
from .peq import ImportError_, ascii_plot, auto_preamp, parse_apo, peak, round_down, to_apo_text
from .hidraw import HidrawLink


def open_session(dac: Dac) -> tuple[HidrawLink, FiioSession]:
    try:
        link = HidrawLink(dac.node.path, dac.model.report_id)
    except PermissionError:
        raise SystemExit(f"daccmd: no permission on {dac.node.path}; see contrib/70-daccmd.rules in the README") from None
    return link, FiioSession(link)


def read_state(dac: Dac, s: FiioSession, with_raw: bool = False) -> dict:
    """Every readable value. A setting that does not answer gets None."""
    st = {"id": dac.id, "model": dac.model.name, "node": dac.node.path, "info": {}, "settings": {}, "raw": {}}
    for i in dac.model.infos:
        try:
            st["info"][i.attr] = i.fmt(s.get(i.cmd))
        except ProtocolError:
            st["info"][i.attr] = None
    for x in dac.model.settings:
        try:
            st["settings"][x.attr] = x.decode(s.get(x.cmd, x.get_args()))
        except (ProtocolError, IndexError):
            st["settings"][x.attr] = None
    if with_raw:
        for c in dac.model.unidentified:
            try:
                st["raw"][f"{c:#04x}"] = s.get(c).hex(" ")
            except ProtocolError:
                st["raw"][f"{c:#04x}"] = None
    return st


def print_status(dac: Dac, st: dict, show_raw: bool) -> None:
    m = dac.model
    info = "  ".join(f"{k}={v}" for k, v in st["info"].items() if v is not None)
    print(f"{dac.id}  {m.name}  [{dac.node.path}, {dac.node.vid:04x}:{dac.node.pid:04x}]  {info}")
    vals = st["settings"]
    rows = []
    for x in m.settings:
        v = vals.get(x.attr)
        shown = "(no reply)" if v is None else x.show(v)
        if x.attr == "volume" and v is not None:
            shown = f"{v}/{x.top(vals)}"
        if x.attr == "eq" and v is not None and (label := vals.get(_name_attr(m, v))):
            shown = f"{shown} ({label})"
        rows.append((x.attr, shown, "rw" if x.writable else "ro", x.choices_text(vals), x.note))
    w = [max(len(r[i]) for r in rows) for i in range(4)]
    print(f"  {'ATTR':<{w[0]}}  {'VALUE':<{w[1]}}  RW  {'ACCEPTS':<{w[3]}}  NOTE")
    for a, v, rw, ch, note in rows:
        print(f"  {a:<{w[0]}}  {v:<{w[1]}}  {rw}  {ch if rw == 'rw' else '':<{w[3]}}  {note}".rstrip())
    if show_raw and st["raw"]:
        print("  unidentified registers: " + ", ".join(f"{k}={v}" for k, v in st["raw"].items()))


def _name_attr(model, slot: int) -> str | None:
    """The status attribute holding the stored name of preset slot `slot`, if the model has one."""
    return next((x.attr for x in model.settings if x.kind == "name" and x.slot == slot), None)


# ---------------------------------------------------------------- commands

def cmd_list(args) -> int:
    dacs = discover()
    if not dacs:
        print("no supported DAC connected", file=sys.stderr)
        return 1
    for i, d in enumerate(dacs):
        print(f"{i}  {d.id:<10} {d.model.name:<18} {d.node.path}  {d.node.phys}")
    return 0


def cmd_status(args) -> int:
    dacs = discover()
    if args.dac:
        dacs = [resolve(dacs, args.dac)]
    if not dacs:
        print("no supported DAC connected", file=sys.stderr)
        return 1
    out, rc = [], 0
    for d in dacs:
        link, s = open_session(d)
        with link:
            try:
                st = read_state(d, s, with_raw=args.all)
            except OSError as e:
                print(f"{d.id}: {e}", file=sys.stderr)
                rc = 1
                continue
        if args.json:
            out.append(st | {"writable": [x.attr for x in d.model.settings if x.writable]})
        else:
            print_status(d, st, args.all)
    if args.json:
        print(json.dumps(out, indent=2))
    return rc


def _pick(args) -> tuple[Dac, list[str]]:
    """`set <dac> <attr> <value>`; with one DAC connected the <dac> may be left out."""
    dacs = discover()
    if len(args.rest) == args.need + 1:
        return resolve(dacs, args.rest[0]), args.rest[1:]
    if len(args.rest) == args.need:
        if len(dacs) == 1:
            return dacs[0], args.rest
        raise LookupError("several DACs connected: name one" if dacs else "no supported DAC connected")
    raise SystemExit(f"usage: daccmd {args.cmd} <dac-id> " + " ".join(args.argnames))


def cmd_get(args) -> int:
    dac, (attr,) = _pick(args)
    link, s = open_session(dac)
    with link:
        if attr in [i.attr for i in dac.model.infos]:
            i = next(i for i in dac.model.infos if i.attr == attr)
            print(i.fmt(s.get(i.cmd)))
            return 0
        x = dac.model.setting(attr)
        if not x:
            raise SystemExit(f"daccmd: {dac.id} has no attribute '{attr}' (try: daccmd status {dac.id})")
        print(x.show(x.decode(s.get(x.cmd, x.get_args()))))
    return 0


def cmd_set(args) -> int:
    dac, (attr, value) = _pick(args)
    x = dac.model.setting(attr)
    if not x:
        raise SystemExit(f"daccmd: {dac.id} has no attribute '{attr}' (try: daccmd status {dac.id})")
    if not x.writable:
        raise SystemExit(f"daccmd: {dac.id} {x.attr} is read-only" + (f" ({x.note})" if x.note else ""))
    link, s = open_session(dac)
    with link:
        vals = read_state(dac, s)["settings"]
        cur = vals.get(x.attr)
        try:
            new = x.parse(value, cur, vals)
        except ValueError as e:
            raise SystemExit(f"daccmd: {e}") from None
        if cur == new:
            print(f"{dac.id} {x.attr}: {x.show(cur)} (unchanged)")
            return 0
        if x.kind == "name":
            spec = dac.model.peq
            echo = s.set_slot_name(x.slot, new, spec.user_slots, spec.name_length)
            if x.decode(echo) != new:
                raise SystemExit(f"daccmd: {dac.id} echoed {echo.hex(' ')} to {x.attr}={new}; check with daccmd status")
        else:
            payload = x.encode(new)
            echo = s.set(x.cmd, payload)
            if echo != payload:
                raise SystemExit(f"daccmd: {dac.id} answered {echo.hex(' ')} to {x.attr}={payload.hex(' ')}; check with daccmd status")
        back = x.decode(s.get(x.cmd, x.get_args()))
        if back != new:
            raise SystemExit(f"daccmd: {dac.id} {x.attr} reads back {x.show(back)}, wanted {x.show(new)}")
        before = "(unknown)" if cur is None else x.show(cur)
        print(f"{dac.id} {x.attr}: {before} -> {x.show(back)}")
        if x.attr == "volume-steps":
            vol = dac.model.setting("volume")
            vals[x.attr] = back
            v = vol.decode(s.get(vol.cmd))
            print(f"{dac.id} volume: now {v}/{vol.top(vals)}")
    return 0


def cmd_peq(args) -> int:
    dac, () = _pick(args)
    spec = dac.model.peq
    if not spec:
        raise SystemExit(f"daccmd: {dac.id} has no PEQ support yet")
    if args.import_file:
        if args.find_slot:
            raise SystemExit("daccmd: --find-slot is for reading; --import always names its --slot")
        return peq_import(args, dac)
    for flag in ("slot", "name", "preamp"):
        if getattr(args, flag) is not None:
            raise SystemExit(f"daccmd: --{flag} only goes with --import")
    quiet = args.export == "-"          # stdout carries the export only, so it can be piped
    out = sys.stderr if quiet else sys.stdout
    link, s = open_session(dac)
    with link:
        how = None
        if args.find_slot:
            slot, how = find_active_slot(s, spec, say=lambda m: print(f"  {m}...", file=sys.stderr))
            p = read_peq(s, spec, slot)
        else:
            p = read_peq(s, spec)
    bank = p.pop("bank")
    label = p["slot_name"] + (f" \"{p['slot_label']}\"" if p["slot_label"] else "")

    if args.json:
        print(json.dumps(p | {"heard": dataclasses.asdict(bank)}, indent=2))
        return 0
    if p["eq_off"]:
        print(f"{dac.id}  EQ off ({label}, slot {p['slot']}): nothing is applied", file=out)
        if args.export or args.graph:
            raise SystemExit("daccmd: EQ is off; select a preset first (daccmd set <dac> eq user1)")
        return 0

    pre = (f"preamp {p['preamp_db']:+.1f} dB (register {p['preamp_register_db']:+.1f})" if p["preamp_db"] is not None
           else f"preamp register {p['preamp_register_db']:+.1f} dB (heard level unverified on stock presets)")
    print(f"{dac.id}  preset {label} (slot {p['slot']})  {pre}", file=out)
    if how:
        print(f"  slot: {how}", file=out)
    elif p["slot_uncertain"]:
        why = "the DAC's answer changed during the read" if p["slot_drifted"] else "after a replug the DAC can report this while a USER slot plays"
        print(f"  note: slot may be wrong ({why}); --find-slot checks (switches through USER slots, audible)", file=out)
    if p["names"]:
        print("  names: " + "  ".join(f"{k}={v or '(empty)'}" for k, v in p["names"].items()), file=out)
    for b, raw in zip(bank.bands, p["bands"]):
        off = "" if b.active else "  (off)"
        print(f"  {raw['band']:>2}  {b.type:<2}  {b.freq_hz:>5} Hz  {b.gain_db:+5.1f} dB  Q {b.q:.2f}{off}", file=out)
    if any(b.type in ("LS", "HS") for b in bank.bands) and spec.shelf_q_scale != 1:
        print(f"  (shelf Q shown as heard: register / {spec.shelf_q_scale:.3g})", file=out)
    print("  " + _peak_line(bank, spec), file=out)

    if args.graph:
        print(file=out)
        print(ascii_plot(bank, width=args.width), file=out)
        print(f"{'':>11}bands only, preamp not included; RBJ biquads at 48 kHz", file=out)

    if args.export:
        export_bank = bank
        title = f"daccmd export: {dac.model.name}, preset {label}"
        if args.auto_preamp:
            export_bank = dataclasses.replace(bank, preamp_db=auto_preamp(bank, spec.preamp_step, spec.preamp_range[0]))
            title += " (auto preamp)"
        elif bank.preamp_db is None:
            export_bank = dataclasses.replace(bank, preamp_db=round(p["preamp_register_db"] - spec.preamp_offset_db, 1))
            title += " (stock preset: preamp level unverified)"
        text = to_apo_text(export_bank, title)
        if args.export == "-":
            sys.stdout.write(text)
        else:
            Path(args.export).write_text(text)
            print(f"wrote {args.export}")
    return 0


def _peak_line(bank, spec) -> str:
    pk, at = peak(bank)
    if pk <= 0:
        return f"peak {pk:+.1f} dB: no boost, preamp 0 dB is enough"
    return f"peak {pk:+.1f} dB at {at:.0f} Hz -> auto preamp {auto_preamp(bank, spec.preamp_step, spec.preamp_range[0]):+g} dB"


def _state_dir() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "daccmd"


def _parse_slot(dac: Dac, text: str) -> int:
    spec = dac.model.peq
    eq = dac.model.setting("eq")
    try:
        slot = eq.parse(text, None, {})
    except ValueError:
        slot = None
    if slot not in spec.user_slots:
        names = ", ".join(spec.slots[u] for u in spec.user_slots)
        raise SystemExit(f"daccmd: --slot must be a USER slot ({names}), not '{text}'")
    return slot


def peq_import(args, dac: Dac) -> int:
    spec = dac.model.peq
    if args.export:
        raise SystemExit("daccmd: --import and --export don't go together")
    if args.slot is None:
        raise SystemExit("daccmd: --import needs --slot (" + ", ".join(spec.slots[u] for u in spec.user_slots) + ")")
    slot = _parse_slot(dac, args.slot)
    try:
        bank, warnings = parse_apo(Path(args.import_file).read_text())
    except OSError as e:
        raise SystemExit(f"daccmd: {e}") from None
    except ImportError_ as e:
        raise SystemExit(f"daccmd: {args.import_file}: {e}") from None
    name = None
    if args.name is not None:
        x = next(x for x in dac.model.settings if x.kind == "name" and x.slot == slot)
        try:
            name = x.parse(args.name, None, {})
        except ValueError as e:
            raise SystemExit(f"daccmd: {e}") from None

    # preamp: explicit > auto > file > 0, always rounded down to the DAC's step (Melody: whole dB)
    step, floor_db = spec.preamp_step, spec.preamp_range[0]
    pk, at = peak(bank)
    if args.preamp is not None:
        pre, why = round_down(args.preamp, step), "from --preamp"
    elif args.auto_preamp:
        pre, why = auto_preamp(bank, step, floor_db), f"auto: peak {pk:+.1f} dB at {at:.0f} Hz"
    elif bank.preamp_db is not None:
        pre, why = round_down(bank.preamp_db, step), "from the file"
    else:
        pre, why = 0.0, "file has none"
    if args.preamp is not None and pre != args.preamp or bank.preamp_db is not None and why == "from the file" and pre != bank.preamp_db:
        why += f", rounded down to the DAC's {step:g} dB step"
    pre = max(pre, floor_db) if args.auto_preamp else pre
    bank = dataclasses.replace(bank, preamp_db=pre)
    try:
        pre_t, regs = compile_bank(bank, spec)
    except ValueError as e:
        raise SystemExit(f"daccmd: {args.import_file} can't go on {dac.id}: {e}") from None

    target = spec.slots[slot]
    print(f"{dac.id}  import {args.import_file} -> {target} (slot {slot})" + (f", name {name}" if name else ""))
    for w in warnings:
        print(f"  warning: {w}")
    print(f"  preamp {pre:+g} dB ({why})")
    if pk + pre > 0.05:
        print(f"  warning: peak {pk:+.1f} dB + preamp {pre:+g} dB can clip by {pk + pre:.1f} dB; --auto-preamp avoids that")
    for i, b in enumerate(bank.bands, 1):
        print(f"  {i:>2}  {b.type:<2}  {b.freq_hz:>5} Hz  {b.gain_db:+5.1f} dB  Q {b.q:.2f}")
    if len(bank.bands) < spec.bands:
        print(f"  {len(bank.bands) + 1:>2}..{spec.bands}  0 dB peaks (padding)")
    if args.graph:
        print()
        print(ascii_plot(bank, width=args.width))
        print(f"{'':>11}bands only, preamp not included; RBJ biquads at 48 kHz")
    if args.dry_run:
        print("dry run: nothing written")
        return 0

    link, s = open_session(dac)
    with link:
        old_name = ""
        if spec.name_length:
            d = s.get(CMD_NAME, bytes([slot]))
            old_name = d[1:1 + spec.name_length].split(b"\0", 1)[0].decode("ascii", "replace") if d and d[0] == slot else ""
        backup_path = _state_dir() / "backups" / f"{dac.id}-{target}-{time.strftime('%Y%m%d-%H%M%S')}.txt"

        def keep_backup(b_pre, b_regs):
            backup_path.parent.mkdir(parents=True, exist_ok=True)
            title = f"daccmd backup: {dac.model.name}, {target}" + (f' "{old_name}"' if old_name else "") + f", {time.strftime('%Y-%m-%d %H:%M:%S')}"
            backup_path.write_text(to_apo_text(regs_to_bank(b_pre, b_regs, spec), title))
            print(f"  backup of {target}: {backup_path}")

        write_bank(s, spec, slot, pre_t, regs, keep_backup, say=lambda m: print(f"  {m}..."))
        print(f"{dac.id} {target}: written, saved and read back")
        if name and name != old_name:
            spec_slots = spec.user_slots
            echo = s.set_slot_name(slot, name, spec_slots, spec.name_length)
            if echo[1:1 + len(name)] != name.encode():
                raise SystemExit(f"daccmd: rename echoed {echo.hex(' ')}; check with daccmd peq")
            print(f"{dac.id} {target}: renamed {old_name or '(empty)'} -> {name}")
    print(f"  undo: daccmd peq {dac.id} --import {backup_path} --slot {target}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="daccmd", description="Read and change settings on USB DACs.")
    ap.add_argument("--version", action="version", version=f"daccmd {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list", help="list connected DACs").set_defaults(fn=cmd_list)

    p = sub.add_parser("status", help="show every connected DAC and its settings")
    p.add_argument("dac", nargs="?", help="only this DAC (id, index or hidrawN)")
    p.add_argument("--json", action="store_true")
    p.add_argument("--all", action="store_true", help="also dump registers whose meaning is unknown")
    p.set_defaults(fn=cmd_status)

    for name, need, argnames, fn, hlp in [
        ("get", 1, ["<attr>"], cmd_get, "print one value"),
        ("set", 2, ["<attr>", "<value>"], cmd_set, "change one setting (dac-id optional with one DAC)"),
        ("peq", 0, [], cmd_peq, "show/export/import EQ: --graph, --export FILE, --import FILE --slot userN"),
    ]:
        p = sub.add_parser(name, help=hlp, usage=f"daccmd {name} [<dac-id>] {' '.join(argnames)}")
        p.add_argument("rest", nargs="*")
        if name == "peq":
            p.add_argument("--json", action="store_true")
            p.add_argument("-g", "--graph", action="store_true", help="draw the frequency response as ASCII")
            p.add_argument("-o", "--export", metavar="FILE", help="save as Equalizer APO / AutoEQ ParametricEQ.txt ('-' = stdout)")
            p.add_argument("--width", type=int, default=72, help="graph width in columns (default 72)")
            p.add_argument("-i", "--import", dest="import_file", metavar="FILE",
                           help="write a ParametricEQ.txt into a USER slot (with --slot), save and verify")
            p.add_argument("--find-slot", action="store_true",
                           help="when the DAC reports a stock slot, find the USER slot really playing (selects each USER slot briefly: audible)")
            p.add_argument("--slot", help="USER slot to import into (user1, user2, user3)")
            p.add_argument("--auto-preamp", action="store_true",
                           help="preamp = just enough attenuation for the peak boost, rounded down to the DAC's step")
            p.add_argument("--preamp", type=float, metavar="DB", help="import with this preamp (rounded down to the DAC's step)")
            p.add_argument("--name", help="also rename the slot (A-Z 0-9)")
            p.add_argument("-n", "--dry-run", action="store_true", help="show what --import would write, write nothing")
        p.set_defaults(fn=fn, need=need, argnames=argnames)

    args = ap.parse_args(argv)
    try:
        return args.fn(args)
    except (LookupError, ProtocolError) as e:
        print(f"daccmd: {e}", file=sys.stderr)
        return 1
    except OSError as e:
        print(f"daccmd: {e} (unplugged?)", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
