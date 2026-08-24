# radioble

**Program radios over Bluetooth LE — works with CHIRP.**

**The best of both worlds**: the wireless convenience of the vendor's
ODMaster app with **CHIRP's local, file-based mass editing** — no cable,
no account, no cloud. Concretely:

- **Bluetooth-enabled radios** (TIDRADIO TD-H8 3rd gen, TD-H3): nothing to
  buy at all — no cable, no dongle, no vendor app, no cloud account. The
  radio itself is the Bluetooth device.
- **Any K-plug radio CHIRP supports**, through the cheap TD-BL-1 Bluetooth
  dongle: `radioble bridge` turns the BLE link into a serial port, so you get
  **CHIRP's full mass-editing of channels and settings, wirelessly**.

Instead of typing channels into a phone app that requires an account,
keeps your lists in the vendor's cloud and only talks to its own curated
device list, you edit a plain **CSV in any spreadsheet**
(CHIRP-compatible), validate it, and write it in seconds — plus offline
editing of the radio's settings (squelch, TOT, power-on messages, FM
presets…), byte-exact backups, and two-way conversion with CHIRP images.

| | radioble | CHIRP | ODMaster |
|---|---|---|---|
| Connection | **Bluetooth LE** (radio's own, or TD-BL-1 dongle) | USB cable | Bluetooth LE |
| Mass channel editing | CSV — any spreadsheet; or CHIRP itself via `bridge`/`convert` | full grid editor | one by one, on a phone |
| Radio settings | offline on a backup image, scriptable | yes | yes |
| Import / export | CSV + `.bin` + CHIRP `.img` | `.img` / CSV | none usable |
| Account / cloud | none | none | account required; channels live in vendor cloud |
| Radios | TIDRADIO BLE family natively; **any radio CHIRP supports** via `bridge` | hundreds (cable) | TIDRADIO + ~100 curated models via the dongle |
| Scripting / CLI | yes (plain files, JSON frames) | GUI-oriented | no |
| Open source | MIT | GPL | closed |

## How it works

These radios' BLE interface (service `FF00`) is a transparent UART bridge
carrying the **same serial clone protocol CHIRP speaks over the cable** —
and the TD-BL-1 dongle is the same bridge with a K-plug on the end. So a
small dependency-free Python script (plus `bleak` for BLE) can do
everything the cable does: read memory, write memory, and everything that
follows from that.

## Supported radios

| radio | how | status |
|---|---|---|
| TIDRADIO TD-H8 3rd gen | built-in BLE, native | **tested** |
| — TD-H8 G3 HAM / GMRS variants | same radio, auto-detected by ident | tested (Normal); locks warn on `build` |
| TIDRADIO TD-H3 (+ variants) | built-in BLE, native (same memory map per CHIRP) | untested — send a `report`! |
| Radtel RT-730 and other family rebrands | candidate: same CHIRP driver, different magic | not yet added — open an issue with a `report` |
| TD-H8 gen 1/2, TD-UV68 | no Bluetooth → via TD-BL-1 dongle + `bridge` + CHIRP | untested |
| **Any K-plug radio CHIRP supports** (Baofeng, Quansheng…) | TD-BL-1 dongle + `bridge` + CHIRP | untested — needs testers |

Model selection is automatic: **BLE name** → **magic probe** (the handshake
tries each known magic until the radio ACKs — G3 units answer both
ODMaster's `…5C14` and CHIRP's `…3C14`) → **ident** (the 8-byte answer:
`P31183` Normal, `P31185` HAM, `P31184` GMRS — same radio, different
accepted TX ranges). `detect` shows all three without touching memory;
`--model`/`--name` override the cascade. Adding a BLE-native model is
mostly copying the magic and memory map from its CHIRP driver into the
`MODELS` table — see *Adding models* below.

## Install

```bash
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt        # just `bleak`
```

| OS | native + dongle programming | `bridge` (pty) |
|---|---|---|
| macOS | **tested** (15.x); grant Bluetooth permission to your terminal | should work — needs testers |
| Linux (incl. Raspberry Pi) | should work (BlueZ) — needs testers | should work — needs testers |
| Windows | should work (WinRT) — needs testers | not supported (no pty) |

## Quick start

Radio on, Bluetooth enabled (menu → Bluetooth → ON), phone disconnected
from it (a connected phone stops the advertising).

```bash
./radioble.py scan                      # nearby BLE devices; supported radios are marked
./radioble.py read backup.bin           # ALWAYS do this first: writing bad data can
                                        # brick a radio; a backup restores everything
./radioble.py dump backup.bin current.csv
./radioble.py build backup.bin channels.csv frames.json
./radioble.py write frames.json         # asks for confirmation
```

Then power-cycle the radio. To see channel names on the display:
menu **MDF-A / MDF-B → NAME**.

`build` uses your backup as the base and changes **only** channel records,
names and the used/scan bitmaps; everything else stays as it is in your
radio. Channels not listed in the CSV are cleared unless you pass
`--keep-others`.

## Channels: CSV in, CSV out

Create, validate, edit — with whatever editor you like; there is
deliberately no editor here, the CSV **is** the interface:

```bash
./radioble.py new channels.csv        # template with example rows
./radioble.py check channels.csv      # lints EVERYTHING in one pass
./radioble.py check channels.csv --variant gmrs   # + firmware-lock warnings
```

`check` collects every problem at once (errors vs warnings): ranges, bands,
duplex/offset coherence, CTCSS/DCS validity, name length/charset,
duplicates, power levels.

Columns are CHIRP's, plus an optional `Power`:

| Column | Values |
|---|---|
| `Location` | channel number, 1–199 |
| `Name` | up to 8 ASCII characters |
| `Frequency` | RX frequency in MHz |
| `Duplex` | `` (simplex), `-`, `+`, `split` (Offset = TX freq), `off` (RX only) |
| `Offset` | MHz |
| `Tone` | `` (none), `Tone` (TX CTCSS), `TSQL` (both ways), `DTCS` |
| `rToneFreq` / `cToneFreq` | CTCSS in Hz |
| `DtcsCode` / `DtcsPolarity` | e.g. `023` / `NN` |
| `Mode` | `FM` (wide) or `NFM` (narrow) |
| `Skip` | `S` to exclude from scan |
| `Power` | `LOW`, `MID`, `HIGH` (default `HIGH`) |
| `TStep`, `Comment` | ignored |

A CHIRP CSV export loads directly. See
[`examples/example-eu.csv`](examples/example-eu.csv) (PMR446, 2m/70cm
calling, repeaters, RX-only airband/marine).

## Settings, offline

Everything ODMaster's "function setup" does, on a backup image, without the
radio present — layout straight from CHIRP's `MEM_FORMAT_H3`:

```bash
./radioble.py settings backup.bin                 # show all + allowed values
./radioble.py settings backup.bin \
    --set squelch=3 --set backlight=10s --set msg1="CALLSIGN" \
    -o setframes.json
./radioble.py write setframes.json
```

Editable: squelch, TOT, roger, language, battery save, backlight, VOX
gain/delay, tail clean, brightness, beep, voice prompt, key autolock, scan
mode, dual watch, power-on display and messages (msg1-3), FM broadcast
presets (fm1…fm25 + fm_vfo), TX/RX LED, priority TX, only-CH mode, breath
LED, AM band, alarm mode, mic gain. Shown read-only until hardware-verified:
firmware-lock flags, VFO A/B, DTMF id/stun/kill. Writes emit **only the
0x20-byte blocks that actually changed** and refuse anything outside the
ranges the vendor app itself writes.

## CHIRP interop

A CHIRP `.img` for this family is exactly the 8-byte ident + raw memory:

```bash
./radioble.py convert backup.bin               # -> backup.img  (open in CHIRP)
./radioble.py convert backup.img               # -> backup.bin  (use here)
./radioble.py convert backup.bin --variant ham # stamp the HAM ident
```

## Bridge: CHIRP over Bluetooth (and the TD-BL-1 dongle)

`bridge` exposes the BLE UART as a **pseudo serial port**, so CHIRP — with
its hundreds of drivers — programs radios wirelessly instead of this tool
re-implementing them:

```bash
./radioble.py scan                        # find the dongle's advertised name
./radioble.py --name "<dongle name>" bridge
# -> serial port ready: /dev/ttysNNN
# CHIRP: Radio > Download from Radio > that port + your radio's model
```

The bridge is a raw pipe (no magic is sent; CHIRP's driver speaks its own
protocol end to end). BLE adds latency, so very timing-sensitive drivers
may need a retry. macOS/Linux only.

## Worked? Send a `report`, not your backup

`report` writes a small JSON with **no frequencies, no names, no codes**:
OS, model, which magic worked, ident, variant, whether the settings/bitmap
blocks read back sane, and how many channels are in use. `--full-check`
reads the whole memory but reports only a SHA-256 fingerprint and any bad
checksums — the data itself is discarded. Attach it to a GitHub issue to
get a model marked tested or a new one added.

```bash
./radioble.py report -o report.json
./radioble.py report --full-check -o report.json
```

## Image diff (reverse-engineering helper)

```bash
./radioble.py diff before.bin after.bin
# 0x0CA9-0x0CA9 (  1 B)  setting squelch     03 -> 05
# 0x1C00-0x1C0F ( 16 B)  msg1                48454c4c4f... -> 43414c4c...
```

Every differing byte range is annotated with its region (channel N, setting
name, bitmaps, DTMF area…). Change one thing in the vendor app, `read`,
`diff` — and you have documented a byte. Mapping contributions welcome.

## Internals

**Frames JSON** — `write` sends raw write frames as hex strings:
`{"chstring": ["5700002000…C3", …]}`. Each frame is `'W' addr(2,BE) 0x20
data(32) checksum`, `checksum = sum(data) & 0xFF`. This is exactly what
ODMaster stores in its SQLite (`ZOFFLINESCHEME.ZCHSTRINGDIC`), so frames
extracted from the app can be written as-is.

**Protocol** — BLE service `FF00`, `FF01` notify (radio→host), `FF02` write
(host→radio):

1. host sends a known magic (e.g. `50 56 4F 4A 48 5C 14`) → radio `06`
2. host `02` → radio 8-byte ident (`P31183/84/85` + `FF FF`)
3. host `06` → radio `06`
4. read: `'R' addr(2) 0x20` → `'W' addr(2) 0x20 data(32) cksum`
5. write: `'W' addr(2) 0x20 data(32) cksum` → `06`
6. host `'E'` to exit

**Memory map** (real radio addresses; CHIRP image offsets = these + 8):

| Address | Content |
|---|---|
| `0x0010 + 16·(n−1)` | channel n: RX lbcd[4], TX lbcd[4] (`FF×4` = RX only), tones lbcd[2]×2, flags |
| `0x0D40 + 8·(n−1)` | channel name, 8 bytes |
| `0x1900` / `0x1920` | "used" / "add to scan" bitmaps, 1 bit per channel |
| `0x0C90…` | settings (see `SETTINGS_MAP` and CHIRP `MEM_FORMAT_H3`) |

Tones: little-endian BCD of Hz×10; DCS: BCD code with `0x80` (N) / `0xC0`
(R) in the high byte; `FFFF` = none.

**Adding models** — for BLE-native radios: take the magic and memory map
from the radio's CHIRP driver, add a `MODELS` entry (`tested=False` guards
writes), and send a `report` + `read`/`dump` sanity check. For everything
else, `bridge` + CHIRP already covers it.

## Credits

- [CHIRP](https://chirpmyradio.com) and its `tdh8.py` driver for the memory
  map and protocol.
- [bleak](https://github.com/hbldh/bleak) for cross-platform BLE.
- This project made extensive use of [Claude](https://claude.com) (Anthropic's
  Claude Code) — from reverse-engineering the vendor app's database to most
  of the code and this README.
