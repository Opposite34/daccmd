# daccmd

**NOTE: I vibed this for personal use**

Read and change USB DAC settings from the command line on Linux. Volume, DAC filter, gain, amp class,
balance, EQ preset and other device settings go over the DAC's own vendor HID interface
(`/dev/hidraw*`), the same channel the vendor's app uses. Pure-stdlib Python, no dependencies.

![daccmd demo: status, set, peq --graph --find-slot, export and a dry-run import](docs/demo.gif)

## Supported DACs

| DAC | id | protocol | docs |
|---|---|---|---|
| FiiO SnowSky Melody | `melody` | FiiO HID | [docs/devices/melody.md](docs/devices/melody.md) |

Each device page lists every attribute, its accepted values, whether it can be written, and any quirks.
`daccmd status` shows the same information live.

## Install

```bash
uv tool install --editable .
```

You can also run it without installing: `PYTHONPATH=src python3 -m daccmd`.

Your desktop session usually already has access to the DAC's hidraw node (`ls -l /dev/hidraw*` shows a `+`).
If you get a permission error, install the udev rule:

```bash
sudo cp contrib/70-daccmd.rules /etc/udev/rules.d/ && sudo udevadm control --reload && sudo udevadm trigger
```

## Use

```bash
daccmd list                        # connected DACs and their ids
daccmd status                      # every connected DAC: settings, values, rw/ro, accepted values
daccmd status <dac> --json         # machine-readable; --all also dumps registers of unknown meaning
daccmd get <dac> <attr>            # print one value
daccmd set <dac> <attr> <value>    # change one setting
daccmd peq <dac>                   # active EQ preset: names, preamp, bands
daccmd peq <dac> --graph           # ...plus an ASCII frequency-response plot
daccmd peq <dac> -o eq.txt         # save as Equalizer APO / AutoEQ ParametricEQ.txt ('-o -' = stdout)
daccmd peq <dac> -i eq.txt --slot user1 [--auto-preamp] [--name NAME] [--dry-run]   # write one
daccmd peq <dac> --find-slot       # find the slot really playing when the DAC reports a stale one
```

`<dac>` can be any of:
- the model id (`melody`, and `melody-2` for a second unit)
- the index from `daccmd list`
- the hidraw node (`hidraw4`)

With a single DAC connected you can leave it out: `daccmd set volume 20`.

Examples:

```bash
daccmd set melody volume 25
daccmd set melody volume +3      # relative, for level attributes
daccmd set melody filter nos
daccmd set melody class h        # attributes and values have short aliases
daccmd set melody balance L2
daccmd set melody eq user1
daccmd set melody user1-name HD650   # rename a USER preset slot (stored in the DAC)
```

### PEQ

daccmd reads and writes EQ in the `ParametricEQ.txt` format that Equalizer APO, AutoEQ, Peace, Wavelet and
squig.link use. Values in the file are as heard: daccmd converts device quirks such as preamp offsets and
shelf Q scaling in both directions.

```bash
daccmd peq melody -i HD650.txt --slot user1 --dry-run --graph   # check it first
daccmd peq melody -i HD650.txt --slot user1 --auto-preamp --name HD650
```

Import steps:
1. Check the whole file against the DAC's limits: band count, frequency, gain, Q, filter types and preamp range.
2. Select the USER slot.
3. Back up what the slot held to `~/.local/state/daccmd/backups/`.
4. Write all bands (an EQ with fewer bands is padded with 0 dB peaks).
5. Save.
6. Read everything back.

It prints the command that re-imports the backup.

**Preamp:**
- Default: the file's `Preamp:` line.
- `--auto-preamp`: computes the attenuation the summed boost needs.
- `--preamp DB`: sets it yourself.
- In every case the value is rounded *down* to the DAC's step (whole dB on the Melody), toward more headroom.
- daccmd warns when the preamp it'll use leaves the peak above 0 dB.

`daccmd peq` shows the peak and the auto preamp for the active preset, and `-o FILE --auto-preamp` exports with
it applied.

### Safety

Every `set` follows the same steps:
1. Read the current state.
2. Validate the value against the device table.
3. Send one write frame.
4. Check the device's echo.
5. Read the value back.

Any mismatch is reported as an error.

What daccmd will write:
- Only attributes marked `rw`. Those writes were verified on real hardware.
- Never the commands that factory-reset, save or rename a device, whatever a device table says.

## Adding a DAC

1. **Protocol:** reuse a module under `src/daccmd/` if the DAC speaks a known protocol (FiiO HID covers most
   FiiO / SnowSky / JadeAudio devices), or add a new one.
2. **Device table:** add a `Model` to `src/daccmd/devices.py`. It needs:
   - the USB vid:pid and the report ID
   - the settings: command, kind, values, and `writable` only for writes you've verified
   - the info reads
3. **Docs:** add a page under `docs/devices/` and a row to the table above.
4. **Tests:** add tests in `tests/` against a simulated device. The tests never touch hardware.

Protocol notes: [docs/protocols/fiio-hid.md](docs/protocols/fiio-hid.md).

## Tests

```bash
PYTHONPATH=src python3 -m unittest discover -s tests
```

## Special thanks

- **[Contour](https://github.com/Chronosauros/contour)** by Chronosaur: an open-source EQ manager for
  USB DACs on Android.
  - daccmd's FiiO device tables (commands, option values, encodings, the frame CRC, and which commands
    must never be sent) come from Contour's research and bench runs.
  - Every write daccmd allows on the Melody was verified on real hardware there first.
  - If you're on Android, use it.
- **[devicePEQ](https://github.com/jeromeof/devicePEQ)** by Jerome O'Flaherty (Pragmatic Audio): the
  WebHID PEQ toolkit behind squig.link device EQ, which documented the FiiO HID PEQ protocol first.
- **u/Master_Cartoonist_16**, whom Contour credits for community help on the Melody.

## License

[Apache-2.0](LICENSE). daccmd includes work derived from Contour (Apache-2.0) and draws on devicePEQ
(0BSD). See [NOTICE](NOTICE) for details.

All product names are trademarks of their owners. daccmd is unofficial and not affiliated with or endorsed
by any DAC maker. Use at your own risk: it writes to your DAC's settings.
