# daccmd

**NOTE: I vibed this for personal use**

Read and change settings on USB DACs from the command line, over the DAC's vendor HID
interface (`/dev/hidraw*`). Stdlib-only Python, no dependencies.

Supported: **FiiO SnowSky Melody** (`2972:0126`).

## Install

```bash
uv tool install --editable .
```

Or run it in place: `python3 -m daccmd` from `src/`, or `PYTHONPATH=src python3 -m daccmd`.

Your desktop session usually already has access to the hidraw node (`ls -l /dev/hidraw*` shows a `+`).
If you get a permission error:

```bash
sudo cp contrib/70-daccmd.rules /etc/udev/rules.d/ && sudo udevadm control --reload && sudo udevadm trigger
```

## Use

```bash
daccmd status                    # every connected DAC, every setting, rw/ro, accepted values
daccmd status melody --json      # machine-readable; --all also dumps registers of unknown meaning
daccmd get melody volume
daccmd set melody volume 25
daccmd set melody volume +3      # relative
daccmd set melody filter nos
daccmd set melody class h        # alias of output: class-ab | class-h
daccmd set melody balance L2     # L12..center..R12
daccmd set melody eq user1       # jazz pop rock dance r&b classic hip-hop user1-3 off
daccmd set volume 20             # dac-id can be left out when only one DAC is connected
daccmd peq melody                # active EQ preset and its 10 bands (read-only for now)
```

A DAC id is its model slug (`melody`, then `melody-2`, …), its index from `daccmd list`, or its
hidraw node (`hidraw4`).

Every `set` reads the current state, validates the value, sends one SET frame, checks the echo and
reads the value back. A mismatch is reported as an error.

## Melody settings

| attr | values | rw | command |
|---|---|---|---|
| volume | 0..60 or 0..120 (follows volume-steps) | rw | 0x02 |
| volume-steps | 60, 120 | rw | 0x0C |
| balance | L12..center..R12 | rw | 0x07 |
| filter | min-fast, linear-fast, min-slow, linear-slow, nos | rw | 0x03 |
| gain | high, low | rw | 0x04 |
| output (class) | class-ab, class-h | rw | 0x05 |
| dre | off, on | rw | 0x32 |
| eq | preset slot | rw | 0x16 |
| mic, light | off, on | rw | 0x12, 0x06 |
| buttons | a, b | rw | 0x0D |
| uac | uac1, uac2 | ro (switching re-enumerates the DAC) | 0x20 |
| brightness, screen-off, rotation, language | | ro (no verified write) | 0x0E, 0x0F, 0x10, 0x11 |

Info: firmware (0x0B) and current sample rate (0x09).

Caveats:
- Only `nos` (4) is confirmed on hardware for `filter`. The order of 0–3 follows FiiO Control's list.
- The `language` and `screen-off` labels come from FiiO's generic config.

## Protocol

HID report 7, 63 bytes. Frame: `HDR1 HDR2 00 SEQ CMD LEN DATA… CRC EE`.
- GET is `BB 0B` and SET is `AA 0A`. The device answers a GET with `BB 0B` and echoes a SET with `AA 0A`.
- CRC is CRC-8/MAXIM over all the bytes before it.
- Replies carry stale bytes after `EE`.

These commands are never sent as a SET: `0x00`, `0x19`–`0x1C` (save/reset), `0x21` (factory
reset), `0x30`, `0x4F`.

The command map comes from [Contour](https://github.com/Chronosauros/contour) and
[devicePEQ](https://github.com/jeromeof/devicePEQ). See [Special thanks](#special-thanks).

## PEQ (next)

PEQ commands: band `0x15`, slot `0x16`, preamp `0x17`, band count `0x18`, save `0x19`.
- Bands: gain ×10, Q ×100, both signed/unsigned big-endian. Shelf Q is stored ×√2.
- Preamp is whole dB only. The register sits +12 dB above what you hear on USER slots.
- Writable slots: USER1–3 (160–162).

## Tests

```bash
PYTHONPATH=src python3 -m unittest discover -s tests
```

The tests run against a simulated Melody and never touch hardware.

## Special thanks

- **[Contour](https://github.com/Chronosauros/contour)** by Chronosaur: an open-source EQ manager for
  USB DACs on Android.
  - The Melody settings in daccmd (commands, option values, balance encoding, the frame CRC, and which
    commands must never be sent) come from Contour's research and bench runs.
  - Every write daccmd allows was verified on a real Melody there first.
  - If you're on Android, use it.
- **[devicePEQ](https://github.com/jeromeof/devicePEQ)** by Jerome O'Flaherty (Pragmatic Audio): the
  WebHID PEQ toolkit behind squig.link device EQ, which documented the FiiO HID PEQ protocol first.
- **u/Master_Cartoonist_16**, whom Contour credits for community help on the Melody.

## License

[Apache-2.0](LICENSE). daccmd includes work derived from Contour (Apache-2.0) and draws on devicePEQ
(0BSD). See [NOTICE](NOTICE) for details.

FiiO, SnowSky and Melody are trademarks of their owners. daccmd is unofficial and is not affiliated
with or endorsed by FiiO. Use at your own risk: it writes to your DAC's settings.
