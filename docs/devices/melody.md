# FiiO SnowSky Melody

| | |
|---|---|
| USB id | `2972:0126` (UAC 2.0 mode). UAC 1.0 mode reports `2972:0127`, which daccmd doesn't recognise yet. |
| daccmd id | `melody` |
| protocol | [FiiO HID](../protocols/fiio-hid.md), report 7 |
| tested | firmware 1.3.0, on Linux |

## Settings

| attr | values | rw | cmd |
|---|---|---|---|
| volume | 0..60 or 0..120 (follows volume-steps); `+N` / `-N` relative | rw | 0x02 |
| volume-steps | `60`, `120` | rw | 0x0C |
| balance | `L12`..`center`..`R12` | rw | 0x07 |
| filter | `min-fast`, `linear-fast`, `min-slow`, `linear-slow`, `nos` | rw | 0x03 |
| gain | `high`, `low` | rw | 0x04 |
| output (alias `class`) | `class-ab`, `class-h` | rw | 0x05 |
| dre | `off`, `on` | rw | 0x32 |
| eq (alias `preset`) | `jazz` `pop` `rock` `dance` `r&b` `classic` `hip-hop` `user1` `user2` `user3` `off` | rw | 0x16 |
| user1-name, user2-name, user3-name | 1..8 characters, `A-Z` `0-9` (lower case is upper-cased) | rw | 0x30 |
| mic | `off`, `on` | rw | 0x12 |
| light | `off`, `on` | rw | 0x06 |
| buttons | `a`, `b` | rw | 0x0D |
| uac | `uac1`, `uac2` | ro | 0x20 |
| brightness | 1..5 | ro | 0x0E |
| screen-off | `15s` … `30min` | ro | 0x0F |
| rotation | `off`, `on` | ro | 0x10 |
| language | `chinese`, `english` | ro | 0x11 |

Info: `firmware` (0x0B) and `sample-rate` (0x09).

Two GET registers answer but have no known meaning yet: `0x01` (reads 120, possibly the volume limit) and `0x08`.
`daccmd status melody --all` dumps them.

## Notes

- **Writable** means Contour wrote the setting, saw the echo, read it back and restored it on a real Melody.
- **Read-only** means one of two things:
  - no write was ever verified (the screen settings), or
  - a write re-enumerates the DAC (`uac`).
- **filter:** only `nos` (4) is confirmed on hardware. The order of 0–3 follows FiiO Control's list.
- **language** and **screen-off:** labels come from FiiO's generic config and are unconfirmed on the Melody.
- **volume-steps:** switching from 60 to 120 doubles the volume number at the same loudness, and switching back halves it.

## PEQ

Ten bands. Seven filter types are accepted: PK, LS, HS, BP, LP, HP, AP.

| | |
|---|---|
| slots | stock 0–6, USER1–3 = 160–162 (writable), Close EQ = 240 |
| band gain | -24..+12 dB (FiiO Control limits it to ±12) |
| Q | 0.1..10. Shelf Q is stored ×√2. |
| preamp | Whole dB only. The register holds what you hear on USER slots **+12 dB**: register 0 plays 12 dB below Close EQ. |
| save | `0x19 slot` after writing bands |

Notes:
- The slot query (`0x16`) can return stale data:
  - **After a replug** (seen on firmware 1.3.0, and in Contour too): it answers `00` (jazz) while a USER slot plays. The bands it reads are the ones really playing.
  - On older firmware, after band or preamp traffic.
  - It's right straight after a select or a save. A reported USER slot or `off` is trusted.
- `daccmd peq` says when the slot it read may be wrong. `daccmd peq --find-slot` settles it:
  1. Read the playing bank.
  2. Select USER1, USER2 and USER3 in turn, confirming each select, and compare their banks.
  3. If one matches, stay on it: the sound ends up as it was, and the DAC reports the slot correctly from then on.
  4. If none matches, select the reported preset again.
  - The EQ switches audibly during the scan. Two USER slots holding the same bank resolve to the first one.
- `daccmd peq melody` reads the active preset and the three USER names.
  - `--graph` draws the response.
  - `-o FILE` exports it as ParametricEQ.txt with the preamp offset and shelf Q undone.
  - On a stock preset the heard preamp level is unverified. The export then applies the USER-slot law and says so in its header line.
- `daccmd peq melody -i FILE --slot user1|user2|user3` writes a ParametricEQ.txt (see below).

### Import (write)

| limit | value |
|---|---|
| filters | up to 10. Fewer are padded with `PK 100 Hz 0 dB Q 1.00`, the padding FiiO's web tool uses. |
| types | PK, LSC/LS, HSC/HS: the types FiiO Control offers. Contour also wrote LP/HP/BP/AP, but daccmd keeps them off. |
| frequency | 20..20000 Hz, whole Hz |
| gain | -24..+12 dB, 0.1 dB steps |
| Q | 0.1..10 for peaks, 0.1..7.07 for shelves (the register holds Q×√2, up to 10) |
| preamp | -24..0 dB, **whole dB**. The register holds preamp + 12. Values are rounded down. |

The sequence is Contour's write plan for SnowSky units:
1. Select the slot (`0x16`, echo) and wait 300 ms. Confirm the slot (`0x16` is only reliable right after a select).
2. Back up the preamp, count and bands to a file.
3. Write the preamp (`0x17`) and the count `10` (`0x18`), then wait 100 ms.
4. Write the 10 bands (`0x15`), checking each echo, then wait 100 ms.
5. SAVE (`0x19 slot`; the Melody answers `00 EE` rather than echoing) and wait 800 ms.
6. Confirm the slot again, then read the preamp and every band back.
   - Q may read back a hair off (300 → 301). A drift of up to 1 + Q/250 hundredths counts as equal.
   - Any other difference is reported as an error.

`0x19` stays on the never-send list. Only `FiioSession.save_bank` sends it, and only into a USER slot.

### Slot names

- Read: `GET 0x30 <slot id>` (`a0`–`a2`). The reply has LEN 9: the slot id, then an 8-byte NUL-padded name.
- Write: `SET 0x30 <slot id> <name>`.
  - daccmd always sends the full 8-byte field, NUL padded. A shorter write can leave a stray byte in the field.
  - The echo carries the stored field, upper-cased.
- Characters: FiiO's app allows only English letters and numbers, up to 8.
- No SAVE is sent: the name is stored as soon as it's written. If it doesn't survive an unplug, open an issue.
- `0x30` stays on the never-send list for ordinary writes. Only the rename path, which checks the slot and the name, sends it.
