# FiiO / SnowSky vendor HID protocol

FiiO and SnowSky USB DACs and dongles use this protocol. Implementation: [`src/daccmd/fiio.py`](../../src/daccmd/fiio.py).

## Transport

- A vendor HID collection on interface 0, reached through `/dev/hidrawN`.
- 63-byte reports, zero-padded. The report ID depends on the model: 7 on the Melody. devicePEQ uses 2 for some JadeAudio models.
- Every model sets its own report ID in `src/daccmd/devices.py`.

## Frame

```
HDR1 HDR2 00 SEQ CMD LEN DATA[LEN] CRC EE
```

| field | meaning |
|---|---|
| `BB 0B` | GET (query). The device answers with `BB 0B`. |
| `AA 0A` | SET (write). The device echoes it back with `AA 0A`. |
| `SEQ` | Sequence number. The host may send 0. Replies carry the device's own counter. |
| `CMD` | Command / register. |
| `LEN` | Number of data bytes. |
| `CRC` | CRC-8/MAXIM (reflected poly 0x31, init 0) over every byte before it. |
| `EE` | End marker. |

Notes:
- Replies carry stale bytes after `EE`, so only `LEN` data bytes count.
- An unknown GET is answered with a short `00 EE` frame.
- daccmd matches a reply by its header and `CMD`.

Example (volume 59 on the Melody): `AA 0A 00 00 02 01 3B 29 EE` → echo `AA 0A 00 xx 02 01 3B .. EE`.

## Never sent as a SET

`0x00`, `0x19`–`0x1C` (save / reset), `0x21` (**factory reset**), `0x30` (name), `0x4F`.
`FiioSession.set` refuses these whatever the model table says.
- Renaming (`0x30`) goes only through `FiioSession.set_slot_name`. That path accepts a USER slot of the model and a name matching `[A-Z0-9]{1,n}`, and nothing else.
- SAVE (`0x19`) goes only through `FiioSession.save_bank`, into a USER slot of the model, as the last step of `write_bank`. `write_bank` selects and confirms the slot, backs it up, writes, saves and reads everything back.

## Common commands

Meanings differ per model. Check the device page before trusting one.

| cmd | usual meaning |
|---|---|
| `0x02` | volume |
| `0x03` | DAC filter |
| `0x04` | gain |
| `0x05` | amp class / output mode |
| `0x06` | indicator light |
| `0x07` | channel balance (2 bytes: left attenuation, right attenuation) |
| `0x09` | current sample rate (0 = 32 kHz … 10 = 768 kHz, 11–14 = DSD64–DSD512) |
| `0x0B` | firmware version |
| `0x0C` | volume steps |
| `0x0D` | button mode |
| `0x12` | in-line mic |
| `0x20` | UAC 1.0 / 2.0. Switching it re-enumerates the device, so daccmd treats it as read-only. |
| `0x32` | DRE |

## PEQ

| cmd | GET | SET |
|---|---|---|
| `0x15` band | data `idx` → `idx gainH gainL freqH freqL qH qL type` | same 8 bytes |
| `0x16` preset slot | → `slot` | `slot` |
| `0x17` preamp | → `hi lo` (signed, ×10 dB) | same |
| `0x18` band count | → `n` | `n` |
| `0x19` save | — | `slot` (persists the bank) |
| `0x30` slot name | data `slot` → `slot name[n]` (NUL padded) | `slot name[n]`, A-Z 0-9 |

Encoding details:
- Gain is signed, ×10, big-endian. Frequency is in Hz, big-endian. Q is ×100, big-endian.
- Type codes: 0 PK, 1 LS, 2 HS, 3 BP, 4 LP, 5 HP, 6 AP.
- Some models store shelf Q multiplied by √2.
- Some models apply a preamp register offset.
- Slot names: SnowSky models address the name by slot id (160–162) with an 8-byte field. The KA15 uses index 0–2 and a 7-byte field. Some models (JA11, K13 R2R) don't answer `0x30` at all: never send it to them.

The device pages list the per-model quirks.

## Sources

- [Contour](https://github.com/Chronosauros/contour) (Apache-2.0): bench-verified captures and settings tables.
- [devicePEQ](https://github.com/jeromeof/devicePEQ) (0BSD): PEQ commands and frame layout.
