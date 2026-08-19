#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Unpack the Manta DVBT018 flash dump into separate images ready for Ghidra.

    python export_for_ghidra.py

Creates a ghidra/ directory with three code images and the import notes.
(The boot logo is carved out separately, by extract_images.py.) None of the
base addresses are guesses:
  * IPL   - the code at offset 0 jumps to 0x94000600, plain in the disassembly,
  * MBoot - base 0x830F0180 is confirmed both by the command-name pointers
            (16/17) and by the boot log itself: "Now running in RAM - U-Boot
            at: 830F0180",
  * app   - 0x80000180 / entry 0x80000224 come from the header at 0x32000 and
            from bootcmd in the environment.
"""
import lzma
import os
import struct

IMG = "Manta_DVBT2_DVBT018.bin"
OUT = "ghidra"

IPL_OFF, IPL_END, IPL_BASE = 0x00000, 0x0B500, 0x94000000
MBOOT_LZMA, MBOOT_BASE = 0x0B500, 0x830F0180
APP_HDR = 0x32000


def unlzma(blob, off):
    return lzma.LZMADecompressor(format=lzma.FORMAT_ALONE).decompress(blob[off:])


def main():
    data = open(IMG, "rb").read()
    os.makedirs(OUT, exist_ok=True)

    # The application image header is big-endian even though the CPU is not.
    magic, csize, load, entry, doff = struct.unpack_from(">5I", data, APP_HDR)
    assert magic == 0xDEADBEEF, "no DEADBEEF signature at 0x%X" % APP_HDR

    ipl = data[IPL_OFF:IPL_END]
    mboot = unlzma(data, MBOOT_LZMA)
    app = unlzma(data, doff)

    j = data.find(b"\xff\xd8\xff", 0x2D000)
    logo = data[j:data.find(b"\xff\xd9", j) + 2]

    files = [
        ("ipl_0x94000000.bin",   ipl,   IPL_BASE,   "MIPS:LE:32:default"),
        ("mboot_0x830F0180.bin", mboot, MBOOT_BASE, "MIPS:LE:32:default"),
        ("app_0x80000180.bin",   app,   load,       "MIPS:LE:32:default + ISA_MODE=1 (microMIPS)"),
    ]
    for name, blob, base, lang in files:
        open(os.path.join(OUT, name), "wb").write(blob)
        print("%-24s %8d B  base 0x%08X  %s" % (name, len(blob), base, lang))

    notes = """# Importing into Ghidra - Manta DVBT018 (MStar MST297B)

Every image is a raw binary. On import choose Format: "Raw Binary" and set
the language and Base Address by hand.

| file | language | Base Address | notes |
| --- | --- | --- | --- |
| ipl_0x94000000.bin | MIPS:LE:32:default | 0x94000000 | reset vector, cache and MIU init |
| mboot_0x830F0180.bin | MIPS:LE:32:default | 0x830F0180 | MBoot / U-Boot 2011.06 |
| app_0x80000180.bin | MIPS:LE:32:default | 0x80000180 | eCos + Utopia, **microMIPS** |

Application entry point: 0x%08X (from the header at 0x32000 and from bootcmd).

## Important: the application is microMIPS

app_0x80000180.bin will not decode as ordinary MIPS32 - it is microMIPS.
You can tell from the return addresses carrying bit 0 (e.g. $ra = 0x8016E9B7)
and from the 6-byte blocks sitting on 2-byte boundaries.
In Ghidra: select the code range, right click -> Set Register Values ->
ISA_MODE = 1, and only then Disassemble.
IPL and MBoot are ordinary MIPS32 and need none of this.

## Useful starting points

* MBoot, the cmd_tbl_t command table (68 entries, see commands.md):
  'printenv' -> 0x83146240, 'spi_rdc' -> 0x831448CC, 'bootm' -> 0x83145D7C
* MBoot, get_timer() reading the global counter variable: 0x8311EDC8
* MBoot, the "k5ap#" prompt appears once autoboot is interrupted with Enter
* IPL, putchar (UART): 0x94000CB0 - waits for bit 0x20 in LSR 0xBF201328,
  then writes the byte to THR 0xBF201300
* MStar peripherals (RIU) live at 0xBF000000-0xBF3FFFFF

## Flash map (4 MiB)

    0x000000  IPL / MIPS32 startup code
    0x00B500  LZMA -> MBoot, 405280 B, base 0x830F0180
    0x02D000  JPEG, boot logo, 20382 B
    0x032000  DEADBEEF header (big-endian fields)
    0x03201C  LZMA -> eCos application, 6328740 B, base 0x80000180
    0x3FE000  environment variables (4 KiB, CRC32 at the start)
    0x3FF000  backup copy of the environment
""" % entry
    open(os.path.join(OUT, "README.md"), "w", encoding="utf-8").write(notes)
    print("%-24s %8d B" % ("README.md", len(notes)))


if __name__ == "__main__":
    main()
