# SPDX-License-Identifier: Apache-2.0
"""daccmd: read and change settings on USB DACs from the command line."""

from __future__ import annotations

import argparse
import dataclasses
import json
import sys
from pathlib import Path

from . import __version__
from .devices import Dac, discover, resolve
from .fiio import FiioSession, ProtocolError, read_peq
from .peq import ascii_plot, to_apo_text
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
    link, s = open_session(dac)
    with link:
        p = read_peq(s, spec)
    bank = p.pop("bank")
    label = p["slot_name"] + (f" \"{p['slot_label']}\"" if p["slot_label"] else "")

    if args.json:
        print(json.dumps(p | {"heard": dataclasses.asdict(bank)}, indent=2))
        return 0
    quiet = args.export == "-"          # stdout carries the export only, so it can be piped
    out = sys.stderr if quiet else sys.stdout

    if p["eq_off"]:
        print(f"{dac.id}  EQ off ({label}, slot {p['slot']}): nothing is applied", file=out)
        if args.export or args.graph:
            raise SystemExit("daccmd: EQ is off; select a preset first (daccmd set <dac> eq user1)")
        return 0

    pre = (f"preamp {p['preamp_db']:+.1f} dB (register {p['preamp_register_db']:+.1f})" if p["preamp_db"] is not None
           else f"preamp register {p['preamp_register_db']:+.1f} dB (heard level unverified on stock presets)")
    print(f"{dac.id}  preset {label} (slot {p['slot']})  {pre}", file=out)
    if p["names"]:
        print("  names: " + "  ".join(f"{k}={v or '(empty)'}" for k, v in p["names"].items()), file=out)
    for b, raw in zip(bank.bands, p["bands"]):
        off = "" if b.active else "  (off)"
        print(f"  {raw['band']:>2}  {b.type:<2}  {b.freq_hz:>5} Hz  {b.gain_db:+5.1f} dB  Q {b.q:.2f}{off}", file=out)
    if any(b.type in ("LS", "HS") for b in bank.bands) and spec.shelf_q_scale != 1:
        print(f"  (shelf Q shown as heard: register / {spec.shelf_q_scale:.3g})", file=out)

    if args.graph:
        print(file=out)
        print(ascii_plot(bank, width=args.width), file=out)
        print(f"{'':>11}bands only, preamp not included; RBJ biquads at 48 kHz", file=out)

    if args.export:
        export_bank = bank
        title = f"daccmd export: {dac.model.name}, preset {label}"
        if bank.preamp_db is None:
            export_bank = dataclasses.replace(bank, preamp_db=round(p["preamp_register_db"] - spec.preamp_offset_db, 1))
            title += " (stock preset: preamp level unverified)"
        text = to_apo_text(export_bank, title)
        if args.export == "-":
            sys.stdout.write(text)
        else:
            Path(args.export).write_text(text)
            print(f"wrote {args.export}")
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
        ("peq", 0, [], cmd_peq, "show the active EQ preset; --graph, --export FILE"),
    ]:
        p = sub.add_parser(name, help=hlp, usage=f"daccmd {name} [<dac-id>] {' '.join(argnames)}")
        p.add_argument("rest", nargs="*")
        if name == "peq":
            p.add_argument("--json", action="store_true")
            p.add_argument("-g", "--graph", action="store_true", help="draw the frequency response as ASCII")
            p.add_argument("-o", "--export", metavar="FILE", help="save as Equalizer APO / AutoEQ ParametricEQ.txt ('-' = stdout)")
            p.add_argument("--width", type=int, default=72, help="graph width in columns (default 72)")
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
