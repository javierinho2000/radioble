#!/usr/bin/env python3
"""radioble - program radios over Bluetooth LE.  Works with CHIRP.

Born as tdh8-ble for the TIDRADIO TD-H8 3rd gen; the name grew with the scope.

No cable, no vendor app, no cloud account. The radio exposes a BLE UART bridge
(service FF00, FF01 notify / FF02 write) that carries the same serial clone
protocol CHIRP uses over the programming cable.

Subcommands:
  scan                               list nearby BLE devices
  detect                             connect + identify family/variant (no read)
  report [-o OUT.json]               anonymized compatibility report (safe to
                                     attach to a GitHub issue: no freqs/names)
  read  OUT.bin                      dump the radio's memory (backup!)
  dump  IMAGE.bin OUT.csv            convert a memory image to a CHIRP-style CSV
  build BASE.bin CHANNELS.csv OUT.json  merge CSV channels into a base image and
                                     emit the write frames (JSON)
  write FRAMES.json                  send the frames to the radio
  settings IMAGE.bin                 show radio settings from an image
  settings IMAGE.bin --set K=V -o F.json  change settings, emit write frames
  bridge                             expose the BLE UART as a pseudo serial
                                     port so CHIRP itself can use it (also for
                                     the TD-BL-1 dongle -> any K-plug radio)

Typical workflow:
  radioble.py read backup.bin
  radioble.py dump backup.bin current.csv
  radioble.py build backup.bin channels.csv frames.json
  radioble.py write frames.json

Model selection is automatic when possible (BLE name -> magic probe -> ident),
see MODELS/VARIANTS below. Only the TD-H8 G3 is hardware-tested; everything
else is derived from CHIRP's tdh8.py driver and needs a tester. See README.
"""
__version__ = "1.0.0"

import argparse
import asyncio
import csv
import json
import os
import platform
import struct
import sys
import time

# --------------------------------------------------------------------------
# Radio models.  Layout/protocol constants come from CHIRP (chirp/drivers/
# tdh8.py).  CHIRP image offsets = radio address + 8 (CHIRP prefixes the
# 8-byte ident); everything here uses REAL radio addresses.
#
# A "model" = family (memory layout + BLE name + magics) ; the *variant*
# (Normal / HAM / GMRS) is NOT a different radio: same magic, distinguished
# by the 8-byte ident answer (P31183/P31185/P31184) and by which TX
# frequencies the firmware accepts.
# --------------------------------------------------------------------------
MAGIC_ODMASTER_G3 = bytes.fromhex("50564F4A485C14")  # 'PVOJH\x5c\x14' - what ODMaster sends (= CHIRP's TD-H3 magic)
MAGIC_CHIRP_G3 = bytes.fromhex("50564F4A483C14")     # 'PVOJH\x3c\x14' - what CHIRP sends to a G3
MAGIC_H8_G12 = bytes.fromhex("50564F4A481C14")       # gen 1/2 (no BLE; via TD-BL-1 dongle only)

_H3_LAYOUT = dict(
    memsize=0x1F40,
    # address ranges the vendor app reads/writes (everything else untouched)
    ranges=[(0x0000, 0x1380), (0x1800, 0x18E0), (0x1900, 0x1980),
            (0x1C00, 0x1C40), (0x1F20, 0x1F40)],
    # ranges we touch when writing channels only
    channel_ranges=[(0x0000, 0x0C80), (0x0D40, 0x1380), (0x1900, 0x1940)],
    # settings blocks (see SETTINGS_MAP; two 0x20 blocks cover press+settings)
    ch_base=0x0010, ch_size=16, nch=199,
    name_base=0x0D40, name_len=8,
    used_base=0x1900, scan_base=0x1920,
)

MODELS = {
    "td-h8-g3": dict(
        ble_names=["TIDRADIO TD-H8 3"],
        magics=[MAGIC_ODMASTER_G3, MAGIC_CHIRP_G3],
        powers=["LOW", "MID", "HIGH"],     # 2 / 6 / 10 W
        tested=True, **_H3_LAYOUT),
    # Untested: same MEM_FORMAT_H3 layout per CHIRP, also has built-in BLE.
    "td-h3": dict(
        ble_names=["TIDRADIO TD-H3"],
        magics=[MAGIC_ODMASTER_G3],
        powers=["LOW", "HIGH"],            # 2 / 5 W per CHIRP
        tested=False, **_H3_LAYOUT),
}

# ident (8 bytes) -> variant.  Same radio, different firmware lock.
VARIANTS = {
    b"P31183\xff\xff": "normal",
    b"P31185\xff\xff": "ham",
    b"P31184\xff\xff": "gmrs",
}

# TX ranges each locked variant is expected to accept (warn-only; the radio
# itself is the final judge).  normal = whatever the band allows.
VARIANT_TX = {
    "ham":  [(144_000_000, 148_000_000), (420_000_000, 450_000_000)],
    "gmrs": [(462_550_000, 462_725_000), (467_550_000, 467_725_000)],
}

BLE_SVC = "0000ff00-0000-1000-8000-00805f9b34fb"
BLE_NOTIFY = "0000ff01-0000-1000-8000-00805f9b34fb"
BLE_WRITE = "0000ff02-0000-1000-8000-00805f9b34fb"
BLOCK = 0x20


# Settings ("Function setup" in ODMaster).  Layout from CHIRP MEM_FORMAT_H3;
# ALL addresses here are REAL radio addresses (CHIRP image = these + 8).
# spec: (addr, shift, width, values)
#   values = list  -> stored value is an index into it
#   values = (a,b) -> plain integer range a..b
#   values = bool  -> single bit flag
# Names starting with "_" are shown but not writable (need more testing).
# --------------------------------------------------------------------------
SETTINGS_MAP = {
    "squelch":         (0x0CA9, 0, 8, (0, 9)),
    "tot":             (0x0CAA, 0, 8, ["Off", "30s", "60s", "90s", "120s", "150s", "180s", "210s"]),
    "roger":           (0x0CAB, 6, 2, ["Off", "TONE1", "TONE2"]),
    "language":        (0x0CAB, 1, 1, ["Chinese", "English"]),
    "battery_save":    (0x0CAC, 0, 8, (0, 4)),
    "backlight":       (0x0CAD, 0, 8, ["Always on", "5s", "10s", "15s", "30s"]),
    "vox_delay":       (0x0CAE, 0, 8, ["1.05s", "2.0s", "3.0s"]),
    "vox_gain":        (0x0CA7, 0, 3, ["Off", "1", "2", "3", "4", "5"]),
    "tail_clean":      (0x0CA7, 6, 1, bool),
    "brightness":      (0x0C9D, 0, 8, ["5", "4", "3", "2", "1"]),  # raw 0..4 = bright..dim
    "beep":            (0x0CA1, 2, 1, bool),
    "voice_prompt":    (0x0CA1, 0, 1, bool),
    "key_autolock":    (0x0CA1, 4, 1, bool),
    "scan_mode":       (0x0CA1, 6, 2, ["TO", "CO", "SE"]),
    "dual_watch":      (0x0CA3, 2, 1, bool),
    "poweron_disp":    (0x0CA3, 6, 2, ["Off", "Msg", "Icon"]),
    "tx_led":          (0x0CA0, 7, 1, bool),
    "rx_led":          (0x0CA0, 6, 1, bool),
    "priority_tx":     (0x0CA0, 0, 1, ["Edit", "Busy"]),
    "only_ch_mode":    (0x0CAF, 7, 1, bool),
    "breath_led":      (0x0CAF, 4, 3, (0, 7)),
    "am_band":         (0x0CAF, 1, 1, bool),
    "alarm_mode":      (0x0CAF, 0, 1, ["On site", "Alarm"]),
    "mic_gain":        (0x1F20, 0, 8, (0, 9)),
    # read-only markers of the firmware lock (do not write):
    "_lock_ham":       (0x0CA0, 4, 1, bool),
    "_lock_gmrs":      (0x0CA0, 3, 1, bool),
}

# 16-char ASCII string fields (radio addr, length)
STRING_FIELDS = {
    "msg1": (0x1C00, 16),
    "msg2": (0x1C10, 16),
    "msg3": (0x1C20, 16),
}

# FM broadcast presets: 25 slots, lbcd[4] each (Hz/10), + used bitmap + FM VFO
FM_BASE, FM_N, FM_USED, FM_VFO = 0x0CD0, 25, 0x1940, 0x1970
# DTMF (display-only for now: writing needs hardware verification)
DTMF_RO = {"_dtmf_id": (0x1820, 3), "_dtmf_stun": (0x1800, 16), "_dtmf_kill": (0x1810, 16)}
# VFO A/B rx freq (display-only: proper editing needs offset/shift handling)
VFO_RO = {"_vfo_a": 0x1950, "_vfo_b": 0x1960}


def _fm_get(img, i):
    raw = img[FM_BASE + 4*i: FM_BASE + 4*i + 4]
    if raw == b"\xff\xff\xff\xff" or not get_bit(img, FM_USED, i):
        return None
    return lbcd_decode(raw) * 10  # Hz


def settings_decode(img):
    out = {}
    for name, (addr, shift, width, values) in SETTINGS_MAP.items():
        raw = (img[addr] >> shift) & ((1 << width) - 1)
        if values is bool:
            out[name] = bool(raw)
        elif isinstance(values, tuple):
            out[name] = raw
        else:
            out[name] = values[raw] if raw < len(values) else f"raw:{raw}"
    for name, (addr, ln) in STRING_FIELDS.items():
        out[name] = img[addr:addr+ln].rstrip(b"\x00\xff").decode("ascii", "replace")
    for i in range(FM_N):
        hz = _fm_get(img, i)
        out[f"fm{i+1}"] = f"{hz/1e6:.1f}" if hz else "off"
    raw = img[FM_VFO:FM_VFO+4]
    out["fm_vfo"] = f"{lbcd_decode(raw)*10/1e6:.1f}" if raw != b"\xff"*4 else "off"
    for name, (addr, ln) in DTMF_RO.items():
        out[name] = img[addr:addr+ln].rstrip(b"\xff").hex() or "(unset)"
    for name, addr in VFO_RO.items():
        raw = img[addr:addr+4]
        out[name] = f"{lbcd_decode(raw)*10/1e6:.4f} MHz" if raw != b"\xff"*4 else "?"
    return out


def settings_encode(img, changes):
    """Apply {name: value}.  Values may be list labels, ints, bools, strings,
    FM MHz ("100.3" / "off") depending on the field."""
    for name, val in changes.items():
        if name.startswith("_"):
            sys.exit(f"{name} is read-only (needs hardware verification before enabling writes)")
        if name in SETTINGS_MAP:
            addr, shift, width, values = SETTINGS_MAP[name]
            if values is bool:
                raw = 1 if str(val).lower() in ("1", "true", "on", "yes") else 0
            elif isinstance(values, tuple):
                raw = int(val)
                if not values[0] <= raw <= values[1]:
                    sys.exit(f"{name}: {raw} out of range {values[0]}..{values[1]}")
            else:
                m = [i for i, v in enumerate(values) if v.lower() == str(val).lower()]
                if not m:
                    sys.exit(f"{name}: {val!r} not in {values}")
                raw = m[0]
            mask = ((1 << width) - 1) << shift
            img[addr] = (img[addr] & ~mask) | ((raw << shift) & mask)
        elif name in STRING_FIELDS:
            addr, ln = STRING_FIELDS[name]
            enc = str(val).encode("ascii", "strict")[:ln]
            img[addr:addr+ln] = enc.ljust(ln, b"\x00")
        elif name == "fm_vfo" or (name.startswith("fm") and name[2:].isdigit()):
            off = str(val).lower() in ("off", "", "none")
            if name == "fm_vfo":
                img[FM_VFO:FM_VFO+4] = b"\xff"*4 if off else lbcd_encode(int(float(val)*1e6)//10, 4)
            else:
                i = int(name[2:]) - 1
                if not 0 <= i < FM_N:
                    sys.exit(f"{name}: preset out of range 1..{FM_N}")
                if off:
                    img[FM_BASE+4*i:FM_BASE+4*i+4] = b"\xff"*4
                    set_bit(img, FM_USED, i, 0)
                else:
                    mhz = float(val)
                    if not 76.0 <= mhz <= 108.0:
                        sys.exit(f"{name}: {mhz} MHz outside FM band 76-108")
                    img[FM_BASE+4*i:FM_BASE+4*i+4] = lbcd_encode(int(mhz*1e6)//10, 4)
                    set_bit(img, FM_USED, i, 1)
        else:
            sys.exit(f"unknown setting {name!r} (see `settings` output)")


def changed_frames(base, img, m):
    """Write frames for every 0x20 block that differs, asserting each block
    lies inside the vendor-touched ranges (never write unknown territory)."""
    blocks = sorted({i & ~(BLOCK-1) for i in range(len(img)) if img[i] != base[i]})
    for blk in blocks:
        if not any(a0 <= blk and blk + BLOCK <= a1 for a0, a1 in m["ranges"]):
            sys.exit(f"refusing to write block 0x{blk:04X}: outside vendor ranges")
    return [
        (b"W" + blk.to_bytes(2, "big") + bytes([BLOCK]) + bytes(img[blk:blk+BLOCK])
         + bytes([checksum(img[blk:blk+BLOCK])])).hex().upper()
        for blk in blocks
    ]


def lbcd_encode(value, nbytes):
    s = f"{value:0{2 * nbytes}d}"
    return bytes(int(s[i:i + 2], 16) for i in range(0, 2 * nbytes, 2))[::-1]


def lbcd_decode(b):
    return int("".join(f"{x:02x}" for x in b[::-1]))


def tone_encode(mode, value, pol="N"):
    """mode: '' | 'Tone' | 'DTCS'."""
    if not mode:
        return b"\xff\xff"
    if mode == "Tone":
        return lbcd_encode(int(round(float(value) * 10)), 2)
    if mode == "DTCS":
        raw = bytearray(lbcd_encode(int(value), 2))
        raw[1] |= 0x80 if pol == "N" else 0xC0
        return bytes(raw)
    raise ValueError(f"bad tone mode {mode!r}")


def tone_decode(b):
    if b == b"\xff\xff":
        return ("", None, None)
    v = lbcd_decode(b)
    if v == 0:
        return ("", None, None)
    if v >= 12000:
        return ("DTCS", v - 12000, "R")
    if v >= 8000:
        return ("DTCS", v - 8000, "N")
    return ("Tone", v / 10.0, None)


def checksum(data):
    return sum(data) & 0xFF


# --------------------------------------------------------------------------
# Memory image <-> channels
# --------------------------------------------------------------------------
def get_bit(img, base, idx):
    return (img[base + idx // 8] >> (idx % 8)) & 1


def set_bit(img, base, idx, val):
    if val:
        img[base + idx // 8] |= 1 << (idx % 8)
    else:
        img[base + idx // 8] &= ~(1 << (idx % 8)) & 0xFF


def decode_channel(img, m, n):
    """Return a dict for channel n (1-based) or None if empty."""
    a = m["ch_base"] + m["ch_size"] * (n - 1)
    r = img[a:a + 16]
    if r[0] == 0xFF:
        return None
    rx = lbcd_decode(r[0:4]) * 10          # Hz
    tx = None if r[4:8] == b"\xff" * 4 else lbcd_decode(r[4:8]) * 10
    rxt, txt = tone_decode(r[8:10]), tone_decode(r[10:12])
    flags = r[14]
    nb = m["name_base"] + m["name_len"] * (n - 1)
    name = img[nb:nb + m["name_len"]].rstrip(b"\x00\xff").decode("ascii", "replace")
    return dict(
        number=n, name=name, rx=rx, tx=tx, rxtone=rxt, txtone=txt,
        power=m["powers"][(flags >> 4) & 3] if ((flags >> 4) & 3) < len(m["powers"]) else "HIGH",
        narrow=bool(flags & 0x08),
        bcl=bool(r[13] & 0x04), pttid=(r[13] >> 6) & 3, freqhop=bool(r[13] & 0x20),
        scan=bool(get_bit(img, m["scan_base"], n - 1)),
    )


def encode_channel(img, m, ch):
    n = ch["number"]
    a = m["ch_base"] + m["ch_size"] * (n - 1)
    rec = lbcd_encode(ch["rx"] // 10, 4)
    rec += b"\xff" * 4 if ch["tx"] is None else lbcd_encode(ch["tx"] // 10, 4)
    rec += tone_encode(*ch["rxtone"]) + tone_encode(*ch["txtone"])
    b13 = (ch.get("pttid", 0) << 6) | (0x20 if ch.get("freqhop") else 0) | (0x04 if ch.get("bcl") else 0)
    b14 = (m["powers"].index(ch["power"]) << 4) | (0x08 if ch["narrow"] else 0)
    rec += bytes([0, b13, b14, 0])
    img[a:a + 16] = rec
    nb = m["name_base"] + m["name_len"] * (n - 1)
    img[nb:nb + m["name_len"]] = ch["name"].encode("ascii")[:m["name_len"]].ljust(m["name_len"], b"\x00")
    set_bit(img, m["used_base"], n - 1, 1)
    set_bit(img, m["scan_base"], n - 1, ch.get("scan", True))


def clear_channel(img, m, n):
    a = m["ch_base"] + m["ch_size"] * (n - 1)
    img[a:a + 16] = b"\xff" * 16
    nb = m["name_base"] + m["name_len"] * (n - 1)
    img[nb:nb + m["name_len"]] = b"\x00" * m["name_len"]
    set_bit(img, m["used_base"], n - 1, 0)
    set_bit(img, m["scan_base"], n - 1, 0)


# --------------------------------------------------------------------------
# CSV (CHIRP-compatible columns, plus optional Power)
# --------------------------------------------------------------------------
CSV_FIELDS = ["Location", "Name", "Frequency", "Duplex", "Offset", "Tone", "rToneFreq",
              "cToneFreq", "DtcsCode", "DtcsPolarity", "Mode", "TStep", "Skip", "Power", "Comment"]


def csv_to_channels(path, m):
    chans = []
    with open(path, newline="") as f:
        for row in csv.DictReader(f):
            n = int(row["Location"])
            if not 1 <= n <= m["nch"]:
                sys.exit(f"Location {n} out of range 1..{m['nch']}")
            rx = int(round(float(row["Frequency"]) * 1e6))
            duplex = (row.get("Duplex") or "").strip()
            off = int(round(float(row.get("Offset") or 0) * 1e6))
            if duplex == "":
                tx = rx
            elif duplex == "-":
                tx = rx - off
            elif duplex == "+":
                tx = rx + off
            elif duplex == "split":
                tx = off
            elif duplex == "off":
                tx = None
            else:
                sys.exit(f"ch {n}: unsupported Duplex {duplex!r}")
            tmode = (row.get("Tone") or "").strip()
            rtone = float(row.get("rToneFreq") or 88.5)
            ctone = float(row.get("cToneFreq") or 88.5)
            dcs = int(row.get("DtcsCode") or 23)
            pol = (row.get("DtcsPolarity") or "NN")
            if tmode == "":
                rxt, txt = ("", None, None), ("", None, None)
            elif tmode == "Tone":
                rxt, txt = ("", None, None), ("Tone", rtone, None)
            elif tmode == "TSQL":
                rxt, txt = ("Tone", ctone, None), ("Tone", ctone, None)
            elif tmode == "DTCS":
                rxt, txt = ("DTCS", dcs, pol[1]), ("DTCS", dcs, pol[0])
            else:
                sys.exit(f"ch {n}: unsupported Tone mode {tmode!r} (use '', Tone, TSQL, DTCS)")
            mode = (row.get("Mode") or "FM").strip().upper()
            power = (row.get("Power") or "HIGH").strip().upper()
            if power not in m["powers"]:
                sys.exit(f"ch {n}: Power must be one of {m['powers']}")
            chans.append(dict(
                number=n, name=(row.get("Name") or "").strip(), rx=rx, tx=tx,
                rxtone=rxt, txtone=txt, power=power, narrow=(mode == "NFM"),
                scan=(row.get("Skip") or "").strip() != "S",
            ))
    return chans


def channels_to_csv(chans, path):
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        w.writeheader()
        for c in chans:
            rxt, txt = c["rxtone"], c["txtone"]
            tone, rtf, ctf, dcs, pol = "", 88.5, 88.5, 23, "NN"
            if txt[0] == "Tone" and not rxt[0]:
                tone, rtf = "Tone", txt[1]
            elif txt[0] == "Tone" and rxt[0] == "Tone":
                tone, rtf, ctf = "TSQL", txt[1], rxt[1]
            elif txt[0] == "DTCS" and rxt[0] == "DTCS":
                tone, dcs, pol = "DTCS", txt[1], txt[2] + rxt[2]
            elif txt[0] or rxt[0]:
                tone = f"Cross({txt[0] or '-'}->{rxt[0] or '-'})"
            if c["tx"] is None:
                duplex, off = "off", 0
            elif c["tx"] == c["rx"]:
                duplex, off = "", 0
            elif abs(c["tx"] - c["rx"]) <= 20_000_000:
                duplex, off = ("+" if c["tx"] > c["rx"] else "-"), abs(c["tx"] - c["rx"])
            else:
                duplex, off = "split", c["tx"]
            w.writerow(dict(
                Location=c["number"], Name=c["name"], Frequency=f"{c['rx'] / 1e6:.6f}",
                Duplex=duplex, Offset=f"{off / 1e6:.6f}", Tone=tone, rToneFreq=rtf, cToneFreq=ctf,
                DtcsCode=f"{dcs:03d}", DtcsPolarity=pol, Mode="NFM" if c["narrow"] else "FM",
                TStep="12.50", Skip="" if c["scan"] else "S", Power=c["power"], Comment="",
            ))


# --------------------------------------------------------------------------
# Frames (the JSON format): {"chstring": ["57AAAA20<32 bytes><cksum>", ...]}
# Each entry is one complete write frame, hex-encoded:
#   'W' (0x57) | addr (2 bytes, big-endian) | len (0x20) | data | checksum
# checksum = sum(data) & 0xFF.  This is exactly what the vendor app (ODMaster)
# stores in its database, so frames extracted from it can be written as-is.
# --------------------------------------------------------------------------
def image_to_frames(img, ranges):
    frames = []
    for a0, a1 in ranges:
        for a in range(a0, a1, BLOCK):
            d = bytes(img[a:a + BLOCK])
            frames.append((b"W" + a.to_bytes(2, "big") + bytes([BLOCK]) + d + bytes([checksum(d)])).hex().upper())
    return frames


def check_frame(hexstr):
    b = bytes.fromhex(hexstr)
    if b[0] != 0x57 or b[3] != len(b) - 5 or checksum(b[4:-1]) != b[-1]:
        raise ValueError(f"malformed frame {hexstr[:12]}...")
    return b



# --------------------------------------------------------------------------
# BLE link + clone protocol
# --------------------------------------------------------------------------
class Link:
    def __init__(self, client):
        self.c, self.buf, self.ev = client, bytearray(), asyncio.Event()

    def on_notify(self, _, data):
        self.buf += data
        self.ev.set()

    async def send(self, b):
        await self.c.write_gatt_char(BLE_WRITE, b, response=False)

    async def recv(self, n, timeout=3.0):
        t0 = time.time()
        while len(self.buf) < n:
            if time.time() - t0 > timeout:
                raise TimeoutError(f"expected {n} bytes, got {bytes(self.buf).hex()}")
            self.ev.clear()
            try:
                await asyncio.wait_for(self.ev.wait(), timeout=0.5)
            except asyncio.TimeoutError:
                pass
        r = bytes(self.buf[:n])
        del self.buf[:n]
        return r


async def enter_prog_mode(link, magics):
    """Try each known magic until the radio ACKs; return (ident, magic_used).

    The G3 answers both ODMaster's magic and CHIRP's, so the order rarely
    matters -- but probing a list is what lets one binary serve siblings.
    """
    last = None
    for magic in magics:
        await link.send(magic)
        try:
            ack = await link.recv(1, timeout=2.0)
        except TimeoutError as e:
            last = e
            continue
        if ack != b"\x06":
            last = RuntimeError(f"magic {magic.hex()} rejected: {ack.hex()}")
            continue
        await link.send(b"\x02")
        ident = await link.recv(8)
        await link.send(b"\x06")
        if await link.recv(1) != b"\x06":
            raise RuntimeError("radio refused clone")
        return ident, magic
    raise RuntimeError(f"no known magic accepted ({last})")


def variant_of(ident):
    return VARIANTS.get(ident, "unknown")


def check_variant_tx(chans, variant):
    """Warn about channels the firmware lock will probably refuse to TX on."""
    if variant not in VARIANT_TX:
        return []
    bad = [c for c in chans if c["tx"] is not None and
           not any(lo <= c["tx"] <= hi for lo, hi in VARIANT_TX[variant])]
    for c in bad:
        print(f"  WARNING ch {c['number']} ({c['name'] or '-'}): TX {c['tx']/1e6:.4f} MHz "
              f"is outside what a {variant.upper()}-locked radio accepts", file=sys.stderr)
    return bad


async def find_device(a):
    """Resolve which BLE device + model to talk to.

    Cascade: --name override > --model's known names > scan for any known name.
    Returns (device, model_key). With the TD-BL-1 dongle use --name (the
    dongle has its own name and the radio behind it cannot be identified
    until the magic probe).
    """
    from bleak import BleakScanner
    if a.name:
        dev = await BleakScanner.find_device_by_name(a.name, timeout=15.0)
        if not dev:
            sys.exit(f"BLE device {a.name!r} not found")
        return dev, (a.model if a.model != "auto" else "td-h8-g3")
    candidates = ([a.model] if a.model != "auto" else list(MODELS))
    found = await BleakScanner.discover(timeout=10.0, return_adv=True)
    for key in candidates:
        for dev, _adv in found.values():
            if dev.name and dev.name in MODELS[key]["ble_names"]:
                if a.model == "auto":
                    print(f"detected by BLE name: {dev.name!r} -> model {key}")
                return dev, key
    sys.exit("no known radio found (radio on? BT permission? try `scan`, then "
             "--name / --model; with the TD-BL-1 dongle --name is required)")


async def connect(a):
    from bleak import BleakClient
    dev, key = await find_device(a)
    m = MODELS[key]
    client = BleakClient(dev, timeout=20.0)
    await client.connect()
    link = Link(client)
    await client.start_notify(BLE_NOTIFY, link.on_notify)
    await asyncio.sleep(0.3)
    return client, link, m, key


async def start_session(a):
    client, link, m, key = await connect(a)
    try:
        ident, magic = await enter_prog_mode(link, m["magics"])
    except Exception:
        await client.disconnect()
        raise
    v = variant_of(ident)
    print(f"model: {key} | magic: {magic.hex()} | ident: {ident!r} | variant: {v}")
    if v == "unknown":
        print("  NOTE: unrecognized ident -- please run `report` and open an issue!",
              file=sys.stderr)
    return client, link, m, key, ident, magic, v


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------
async def cmd_scan(_):
    from bleak import BleakScanner
    found = await BleakScanner.discover(timeout=10.0, return_adv=True)
    for _, (dev, adv) in sorted(found.items(), key=lambda kv: -kv[1][1].rssi):
        mark = ""
        for key, m in MODELS.items():
            if dev.name and dev.name in m["ble_names"]:
                mark = f"   <-- {key}"
        print(f"{adv.rssi:4d} dBm  {dev.name!r:32}  services={adv.service_uuids}{mark}")


async def cmd_detect(a):
    client, link, *_ = await start_session(a)
    try:
        await link.send(b"E")
    finally:
        await client.disconnect()


async def cmd_report(a):
    """Anonymized compatibility report: identification + structure checks,
    NO frequencies, NO channel names, NO codes. Safe to attach to an issue."""
    import hashlib
    rep = dict(tool="radioble", version=__version__, os=f"{platform.system()} {platform.release()}",
               python=platform.python_version())
    client, link, m, key, ident, magic, v = await start_session(a)
    rep.update(model=key, ble_names=m["ble_names"], magic_used=magic.hex(),
               ident_hex=ident.hex(), ident_ascii=ident.decode("ascii", "replace"),
               variant=v)
    try:
        # settings block (no personal data) + used bitmap (only a count)
        blocks = {}
        for addr in (0x0C80, 0x0CA0, m["used_base"] & ~0x1F):
            await link.send(struct.pack(">cHB", b"R", addr, BLOCK))
            r = await link.recv(5 + BLOCK)
            ok = r[:1] == b"W" and checksum(r[4:-1]) == r[-1]
            blocks[f"0x{addr:04X}"] = "ok" if ok else "BAD"
            if addr == 0x0C80 or addr == 0x0CA0:
                # imagen completa (0xFF) para que settings_decode no se salga
                # al mirar campos que NO hemos leido (fm/msg/mic...)
                blocks.setdefault("_img", bytearray(b"\xff" * m["memsize"]))
                blocks["_img"][addr:addr+BLOCK] = r[4:-1]
            if addr == (m["used_base"] & ~0x1F):
                base = m["used_base"] - addr
                bits = r[4:-1][base:base + (m["nch"] + 7)//8]
                rep["channels_used"] = sum(bin(x).count("1") for x in bits)
        img = blocks.pop("_img", None)
        rep["block_reads"] = blocks
        if img:
            s = settings_decode(img)
            rep["settings_sample"] = {k: s[k] for k in
                ("squelch", "tot", "roger", "language", "backlight", "_lock_ham", "_lock_gmrs")}
        if a.full_check:
            h = hashlib.sha256()
            nblocks = 0
            for a0, a1 in m["ranges"]:
                for addr in range(a0, a1, BLOCK):
                    await link.send(struct.pack(">cHB", b"R", addr, BLOCK))
                    r = await link.recv(5 + BLOCK)
                    if checksum(r[4:-1]) != r[-1]:
                        rep.setdefault("bad_checksums", []).append(f"0x{addr:04X}")
                    h.update(r[4:-1])
                    nblocks += 1
                    print(f"\rfull-check {addr:04x}", end="", flush=True)
            print()
            rep["full_read_blocks"] = nblocks
            rep["memory_sha256"] = h.hexdigest()  # fingerprint only, data discarded
        await link.send(b"E")
    finally:
        await client.disconnect()
    out = json.dumps(rep, indent=2)
    if a.out:
        open(a.out, "w").write(out + "\n")
        print(f"report -> {a.out}  (no frequencies/names included; please attach to your issue)")
    else:
        print(out)


async def cmd_read(a):
    client, link, m, key, ident, magic, v = await start_session(a)
    try:
        img = bytearray(b"\xff" * m["memsize"])
        for a0, a1 in m["ranges"]:
            for addr in range(a0, a1, BLOCK):
                await link.send(struct.pack(">cHB", b"R", addr, BLOCK))
                r = await link.recv(5 + BLOCK)
                if r[:4] != b"W" + struct.pack(">HB", addr, BLOCK):
                    raise RuntimeError(f"unexpected response at {addr:04x}: {r.hex()}")
                if checksum(r[4:-1]) != r[-1]:
                    print(f"\nwarning: bad checksum at {addr:04x}")
                img[addr:addr + BLOCK] = r[4:-1]
                print(f"\rread {addr:04x}", end="", flush=True)
        await link.send(b"E")
        open(a.out, "wb").write(img)
        print(f"\nsaved {a.out} ({len(img)} bytes)")
    finally:
        await client.disconnect()


async def cmd_write(a):
    frames = [check_frame(f) for f in json.load(open(a.frames))["chstring"]]
    if not a.yes:
        print(f"About to write {len(frames)} blocks to the radio. Make sure you have a backup "
              f"(`read`). Continue? [y/N] ", end="", flush=True)
        if input().strip().lower() != "y":
            sys.exit("aborted")
    client, link, m, key, ident, magic, v = await start_session(a)
    try:
        if not m["tested"]:
            print(f"WARNING: model {key} is UNTESTED with this tool.", file=sys.stderr)
            if not a.yes:
                print("Type the model name to confirm you accept the risk: ", end="", flush=True)
                if input().strip() != key:
                    sys.exit("aborted")
        if v in VARIANT_TX:
            print(f"note: radio is {v.upper()}-locked; out-of-band channels will not TX")
        for i, b in enumerate(frames):
            await link.send(b)
            ack = await link.recv(1)
            if ack != b"\x06":
                raise RuntimeError(f"block {b[1:3].hex()} rejected: {ack.hex()}")
            print(f"\rwrote {i + 1}/{len(frames)} @{b[1:3].hex()}", end="", flush=True)
        await link.send(b"E")
        print("\nWRITE COMPLETE. Power-cycle the radio.")
    finally:
        await client.disconnect()


def cmd_dump(a):
    m = MODELS[a.model if a.model != "auto" else "td-h8-g3"]
    img = open(a.image, "rb").read()
    if len(img) == m["memsize"] + 8:
        img = img[8:]   # CHIRP .img: strip ident
    if len(img) != m["memsize"]:
        sys.exit(f"{a.image}: {len(img)} bytes, expected {m['memsize']} (bin) or {m['memsize']+8} (img)")
    chans = [c for n in range(1, m["nch"] + 1) if (c := decode_channel(img, m, n))]
    channels_to_csv(chans, a.out)
    print(f"{len(chans)} channels -> {a.out}")


def cmd_build(a):
    m = MODELS[a.model if a.model != "auto" else "td-h8-g3"]
    base = open(a.base, "rb").read()
    if len(base) != m["memsize"]:
        sys.exit(f"base image is {len(base)} bytes, expected {m['memsize']}")
    img = bytearray(base)
    chans = csv_to_channels(a.csv, m)
    if a.variant != "normal":
        bad = check_variant_tx(chans, a.variant)
        if bad:
            print(f"{len(bad)} channel(s) outside the {a.variant.upper()} lock "
                  f"(they will program, but the radio will refuse to TX)", file=sys.stderr)
    listed = {c["number"] for c in chans}
    if not a.keep_others:
        for n in range(1, m["nch"] + 1):
            if n not in listed:
                clear_channel(img, m, n)
    for c in chans:
        encode_channel(img, m, c)
    frames = image_to_frames(img, m["channel_ranges"])
    json.dump({"chstring": frames}, open(a.out, "w"))
    changed = sum(1 for i in range(len(img)) if img[i] != base[i])
    print(f"{len(chans)} channels from CSV, {changed} bytes differ from base, {len(frames)} frames -> {a.out}")
    if a.image:
        open(a.image, "wb").write(img)
    for c in chans:
        d = decode_channel(img, m, c["number"])
        assert d and d["rx"] == c["rx"] and d["tx"] == c["tx"] and d["name"] == c["name"][:m["name_len"]], c


def cmd_settings(a):
    m = MODELS[a.model if a.model != "auto" else "td-h8-g3"]
    img = bytearray(open(a.image, "rb").read())
    if len(img) != m["memsize"]:
        sys.exit(f"image is {len(img)} bytes, expected {m['memsize']}")
    current = settings_decode(img)
    if not a.set:
        w = max(len(k) for k in current)
        for k, v in current.items():
            ro = "  (read-only)" if k.startswith("_") else ""
            spec = SETTINGS_MAP[k][3]
            opts = ("on/off" if spec is bool else
                    f"{spec[0]}..{spec[1]}" if isinstance(spec, tuple) else "|".join(spec))
            print(f"{k:<{w}}  = {v!s:<10}  [{opts}]{ro}")
        return
    changes = {}
    for kv in a.set:
        if "=" not in kv:
            sys.exit(f"--set expects name=value, got {kv!r}")
        k, v = kv.split("=", 1)
        changes[k.strip()] = v.strip()
    settings_encode(img, changes)
    after = settings_decode(img)
    for k in changes:
        print(f"{k}: {current[k]} -> {after[k]}")
    if not a.out:
        sys.exit("no -o OUT.json given: nothing written (dry-run)")
    frames = changed_frames(open(a.image, "rb").read(), img, m)
    json.dump({"chstring": frames}, open(a.out, "w"))
    print(f"{len(frames)} settings frames -> {a.out}   (send with: write {a.out})")
    if a.image_out:
        open(a.image_out, "wb").write(img)


async def cmd_bridge(a):
    """Expose the BLE UART as a pseudo serial port (pty) so any serial-native
    tool -- CHIRP first of all -- can talk through it.  This is the path for
    programming OTHER radios via the TD-BL-1 dongle: the dongle bridges its
    K-plug to the same FF00/FF01/FF02 BLE service, so `bridge --name <dongle>`
    + CHIRP with its native driver covers every K-plug radio CHIRP supports.
    """
    if platform.system() == "Windows":
        sys.exit("bridge mode needs a pty (macOS/Linux only)")
    client, link, m, key = await connect(a)
    master, slave = os.openpty()
    import tty
    tty.setraw(master)
    path = os.ttyname(slave)
    print(f"serial port ready: {path}")
    print("  e.g. CHIRP: Radio > Download from radio > Port:", path)
    print("  Ctrl-C to stop. (Raw pipe: no magic sent; the tool speaks its own protocol.)")
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()

    def pty_readable():
        try:
            data = os.read(master, 512)
        except OSError:
            stop.set(); return
        if data:
            asyncio.ensure_future(link.send(data))

    def on_notify(_, data):
        try:
            os.write(master, bytes(data))
        except OSError:
            stop.set()

    await client.stop_notify(BLE_NOTIFY)
    await client.start_notify(BLE_NOTIFY, on_notify)
    loop.add_reader(master, pty_readable)
    try:
        await stop.wait()
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        loop.remove_reader(master)
        await client.disconnect()
        os.close(master); os.close(slave)



CTCSS_TONES = [67.0, 69.3, 71.9, 74.4, 77.0, 79.7, 82.5, 85.4, 88.5, 91.5,
    94.8, 97.4, 100.0, 103.5, 107.2, 110.9, 114.8, 118.8, 123.0, 127.3,
    131.8, 136.5, 141.3, 146.2, 151.4, 156.7, 159.8, 162.2, 165.5, 167.9,
    171.3, 173.8, 177.3, 179.9, 183.5, 186.2, 189.9, 192.8, 196.6, 199.5,
    203.5, 206.5, 210.7, 218.1, 225.7, 229.1, 233.6, 241.8, 250.3, 254.1]
DCS_CODES = [23, 25, 26, 31, 32, 36, 43, 47, 51, 53, 54, 65, 71, 72, 73, 74,
    114, 115, 116, 122, 125, 131, 132, 134, 143, 145, 152, 155, 156, 162, 165,
    172, 174, 205, 212, 223, 225, 226, 243, 244, 245, 246, 251, 252, 255, 261,
    263, 265, 266, 271, 274, 306, 311, 315, 325, 331, 332, 343, 346, 351, 356,
    364, 365, 371, 411, 412, 413, 423, 431, 432, 445, 446, 452, 454, 455, 462,
    464, 465, 466, 503, 506, 516, 523, 526, 532, 546, 565, 606, 612, 624, 627,
    631, 632, 654, 662, 664, 703, 712, 723, 731, 732, 734, 743, 754]


def cmd_check(a):
    """Lint a channels CSV: collect EVERY problem instead of dying on the first."""
    m = MODELS[a.model if a.model != "auto" else "td-h8-g3"]
    errs, warns = [], []
    seen = {}
    try:
        rows = list(csv.DictReader(open(a.csv, newline="")))
    except Exception as e:
        sys.exit(f"cannot read {a.csv}: {e}")
    if not rows:
        sys.exit("CSV has no data rows")
    missing = [c for c in ("Location", "Frequency") if c not in rows[0]]
    if missing:
        sys.exit(f"CSV lacks required columns: {missing} (export from CHIRP or use `new`)")
    for i, row in enumerate(rows, 2):  # 2 = first data line in the file
        where = f"line {i} (Location {row.get('Location', '?')})"
        try:
            n = int(row["Location"])
            if not 1 <= n <= m["nch"]:
                errs.append(f"{where}: Location out of range 1..{m['nch']}")
            elif n in seen:
                errs.append(f"{where}: duplicate Location (also line {seen[n]})")
            seen[n] = i
        except ValueError:
            errs.append(f"{where}: Location is not a number")
        try:
            rx = float(row["Frequency"]) * 1e6
            if not 18e6 <= rx <= 600e6:
                errs.append(f"{where}: frequency {row['Frequency']} MHz outside 18-600")
            elif rx < 136e6 and (row.get("Duplex") or "").strip() != "off":
                warns.append(f"{where}: {row['Frequency']} MHz is RX-only on this radio "
                             f"(TX starts at 136); set Duplex=off")
        except ValueError:
            errs.append(f"{where}: Frequency is not a number")
            rx = None
        dup = (row.get("Duplex") or "").strip()
        if dup not in ("", "-", "+", "split", "off"):
            errs.append(f"{where}: Duplex {dup!r} not one of '', -, +, split, off")
        try:
            off = float(row.get("Offset") or 0) * 1e6
            if dup in ("-", "+") and not 0 < off <= 100e6:
                warns.append(f"{where}: odd Offset {row.get('Offset')} MHz for Duplex {dup!r}")
        except ValueError:
            errs.append(f"{where}: Offset is not a number")
        tmode = (row.get("Tone") or "").strip()
        if tmode not in ("", "Tone", "TSQL", "DTCS"):
            errs.append(f"{where}: Tone {tmode!r} not one of '', Tone, TSQL, DTCS "
                        f"(Cross is not supported)")
        for col in ("rToneFreq", "cToneFreq"):
            v = (row.get(col) or "").strip()
            if v and tmode in ("Tone", "TSQL"):
                try:
                    if float(v) not in CTCSS_TONES:
                        warns.append(f"{where}: {col}={v} is not a standard CTCSS tone")
                except ValueError:
                    errs.append(f"{where}: {col} is not a number")
        if tmode == "DTCS":
            try:
                if int(row.get("DtcsCode") or 23) not in DCS_CODES:
                    warns.append(f"{where}: DtcsCode {row.get('DtcsCode')} is not a standard DCS code")
            except ValueError:
                errs.append(f"{where}: DtcsCode is not a number")
            if (row.get("DtcsPolarity") or "NN") not in ("NN", "NR", "RN", "RR"):
                errs.append(f"{where}: DtcsPolarity must be NN/NR/RN/RR")
        mode = (row.get("Mode") or "FM").strip().upper()
        if mode not in ("FM", "NFM"):
            (warns if mode == "AM" else errs).append(
                f"{where}: Mode {mode!r}" + (" (AM is RX-only)" if mode == "AM" else
                                             " not FM/NFM"))
        name = (row.get("Name") or "").strip()
        if len(name) > m["name_len"]:
            warns.append(f"{where}: Name {name!r} longer than {m['name_len']} chars, will be truncated")
        try:
            name.encode("ascii")
        except UnicodeEncodeError:
            errs.append(f"{where}: Name {name!r} has non-ASCII characters")
        power = (row.get("Power") or "HIGH").strip().upper()
        if power not in m["powers"]:
            errs.append(f"{where}: Power {power!r} not in {m['powers']}")
        if (row.get("Skip") or "").strip() not in ("", "S"):
            warns.append(f"{where}: Skip should be empty or 'S'")
    if a.variant != "normal" and not errs:
        chans = csv_to_channels(a.csv, m)
        check_variant_tx(chans, a.variant)
    for e in errs:
        print(f"ERROR   {e}")
    for w in warns:
        print(f"warning {w}")
    print(f"\n{a.csv}: {len(rows)} rows, {len(errs)} errors, {len(warns)} warnings")
    sys.exit(1 if errs else 0)


def cmd_new(a):
    if os.path.exists(a.csv) and not a.force:
        sys.exit(f"{a.csv} exists (use --force to overwrite)")
    demo = [
        dict(Location=1, Name="PMR01", Frequency="446.006250", Duplex="off", Offset="0.000000",
             Tone="", Mode="NFM", Power="LOW"),
        dict(Location=18, Name="2MCALL", Frequency="145.500000", Duplex="", Offset="0.000000",
             Tone="", Mode="FM", Power="HIGH"),
        dict(Location=20, Name="RPT-EX", Frequency="145.650000", Duplex="-", Offset="0.600000",
             Tone="Tone", rToneFreq="88.5", Mode="FM", Power="HIGH"),
    ]
    with open(a.csv, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        w.writeheader()
        base = dict.fromkeys(CSV_FIELDS, "")
        base.update(rToneFreq="88.5", cToneFreq="88.5", DtcsCode="023",
                    DtcsPolarity="NN", TStep="12.50")
        for d in demo:
            row = dict(base); row.update(d)
            w.writerow(row)
    print(f"template -> {a.csv}  (3 example rows: PMR license-free, simplex call, repeater)")
    print("edit with any spreadsheet or CHIRP, validate with `check`, then `build`.")


def cmd_convert(a):
    m = MODELS[a.model if a.model != "auto" else "td-h8-g3"]
    data = open(a.inp, "rb").read()
    idents = {v: k for k, v in VARIANTS.items()}
    if len(data) == m["memsize"]:                      # bin -> CHIRP img
        ident = idents[a.variant]
        out = a.out or a.inp.rsplit(".", 1)[0] + ".img"
        open(out, "wb").write(ident + data)
        print(f"bin -> CHIRP img ({a.variant}: ident {ident!r}) -> {out}")
        print("open it in CHIRP as TIDRADIO TD-H8 (G3 variant is auto-detected)")
    elif len(data) == m["memsize"] + 8:                # CHIRP img -> bin
        ident, body = data[:8], data[8:]
        v = variant_of(ident)
        if v == "unknown":
            print(f"warning: unknown ident {ident!r} in image header", file=sys.stderr)
        out = a.out or a.inp.rsplit(".", 1)[0] + ".bin"
        open(out, "wb").write(body)
        print(f"CHIRP img (ident {ident!r} = {v}) -> bin -> {out}")
    else:
        sys.exit(f"{a.inp}: {len(data)} bytes; expected {m['memsize']} (bin) or {m['memsize']+8} (img)")


def _region_of(addr, m):
    if m["ch_base"] <= addr < m["ch_base"] + m["ch_size"] * m["nch"]:
        return f"channel {1 + (addr - m['ch_base']) // m['ch_size']}"
    if m["name_base"] <= addr < m["name_base"] + m["name_len"] * m["nch"]:
        return f"name ch {1 + (addr - m['name_base']) // m['name_len']}"
    for name, (a0, shift, width, _) in SETTINGS_MAP.items():
        if addr == a0:
            return f"setting {name}"
    for name, (a0, ln) in STRING_FIELDS.items():
        if a0 <= addr < a0 + ln:
            return name
    if FM_BASE <= addr < FM_BASE + 4 * FM_N:
        return f"fm preset {1 + (addr - FM_BASE) // 4}"
    zones = [(m["used_base"], m["used_base"]+0x20, "used bitmap"),
             (m["scan_base"], m["scan_base"]+0x20, "scan bitmap"),
             (FM_USED, FM_USED+4, "fm used bitmap"), (FM_VFO, FM_VFO+4, "fm vfo"),
             (0x1950, 0x1960, "VFO A"), (0x1960, 0x1970, "VFO B"),
             (0x1800, 0x18E0, "DTMF area"), (0x0C90, 0x0C98, "key assignments"),
             (0x0C98, 0x0CB0, "settings area")]
    for a0, a1, name in zones:
        if a0 <= addr < a1:
            return name
    return "?"


def cmd_diff(a):
    m = MODELS[a.model if a.model != "auto" else "td-h8-g3"]
    imgs = []
    for path in (a.img1, a.img2):
        d = open(path, "rb").read()
        if len(d) == m["memsize"] + 8:
            d = d[8:]   # CHIRP img: strip ident
        if len(d) != m["memsize"]:
            sys.exit(f"{path}: unexpected size {len(d)}")
        imgs.append(d)
    x, y = imgs
    diffs = [i for i in range(len(x)) if x[i] != y[i]]
    if not diffs:
        print("images are identical")
        return
    # agrupar contiguos
    groups, start = [], diffs[0]
    for prev, cur in zip(diffs, diffs[1:] + [None]):
        if cur is None or cur != prev + 1:
            groups.append((start, prev))
            start = cur
    for a0, a1 in groups:
        n = a1 - a0 + 1
        print(f"0x{a0:04X}-0x{a1:04X} ({n:3d} B)  {_region_of(a0, m):<18}  "
              f"{x[a0:a1+1][:12].hex()}{'...' if n > 12 else '':<3} -> "
              f"{y[a0:a1+1][:12].hex()}{'...' if n > 12 else ''}")
    print(f"\n{len(diffs)} bytes differ in {len(groups)} region(s)")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--model", default="auto", choices=["auto"] + list(MODELS),
                   help="radio model (default: auto-detect by BLE name)")
    p.add_argument("--name", help="BLE device name override (required for TD-BL-1 dongle)")
    sp = p.add_subparsers(dest="cmd", required=True)
    sp.add_parser("scan")
    sp.add_parser("detect")
    s = sp.add_parser("report"); s.add_argument("-o", "--out")
    s.add_argument("--full-check", action="store_true",
                   help="read the whole memory to verify every block (only a sha256 is reported)")
    s = sp.add_parser("read"); s.add_argument("out")
    s = sp.add_parser("dump"); s.add_argument("image"); s.add_argument("out")
    s = sp.add_parser("build"); s.add_argument("base"); s.add_argument("csv"); s.add_argument("out")
    s.add_argument("--keep-others", action="store_true", help="leave channels not in the CSV untouched (default: clear them)")
    s.add_argument("--image", help="also save the resulting full memory image")
    s.add_argument("--variant", default="normal", choices=["normal", "ham", "gmrs"],
                   help="firmware lock of the target radio, for TX-range warnings (see `detect`)")
    s = sp.add_parser("write"); s.add_argument("frames"); s.add_argument("-y", "--yes", action="store_true")
    s = sp.add_parser("settings"); s.add_argument("image")
    s.add_argument("--set", action="append", metavar="NAME=VALUE")
    s.add_argument("-o", "--out", help="write frames JSON (for `write`)")
    s.add_argument("--image-out", help="also save the modified image")
    s = sp.add_parser("bridge")
    s = sp.add_parser("check"); s.add_argument("csv")
    s.add_argument("--variant", default="normal", choices=["normal", "ham", "gmrs"])
    s = sp.add_parser("new"); s.add_argument("csv"); s.add_argument("--force", action="store_true")
    s = sp.add_parser("convert"); s.add_argument("inp"); s.add_argument("-o", "--out")
    s.add_argument("--variant", default="normal", choices=["normal", "ham", "gmrs"],
                   help="ident to stamp when producing a CHIRP img")
    s = sp.add_parser("diff"); s.add_argument("img1"); s.add_argument("img2")
    a = p.parse_args()
    if a.cmd == "scan": asyncio.run(cmd_scan(a))
    elif a.cmd == "detect": asyncio.run(cmd_detect(a))
    elif a.cmd == "report": asyncio.run(cmd_report(a))
    elif a.cmd == "read": asyncio.run(cmd_read(a))
    elif a.cmd == "write": asyncio.run(cmd_write(a))
    elif a.cmd == "bridge": asyncio.run(cmd_bridge(a))
    elif a.cmd == "dump": cmd_dump(a)
    elif a.cmd == "build": cmd_build(a)
    elif a.cmd == "settings": cmd_settings(a)
    elif a.cmd == "check": cmd_check(a)
    elif a.cmd == "new": cmd_new(a)
    elif a.cmd == "convert": cmd_convert(a)
    elif a.cmd == "diff": cmd_diff(a)


if __name__ == "__main__":
    main()
