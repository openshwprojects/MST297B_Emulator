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
        ("app_0x80000180.bin",   app,   load,       "MIPS:LE:32:default, mixed MIPS32/MIPS16e"),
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
| app_0x80000180.bin | MIPS:LE:32:default | 0x80000180 | eCos + Utopia, **mixed MIPS32 / MIPS16e** |

Application entry point: 0x%08X (from the header at 0x32000 and from bootcmd).

## Important: the application is MIXED MIPS32 / MIPS16e

Earlier versions of these notes said "microMIPS, set ISA_MODE = 1 over the whole
image". Both halves of that were wrong. The 16-bit code is MIPS16e, and only
part of the image is 16-bit at all.

* MIPS32: the entry at 0x80000224, the exception vectors (roughly the first
  32 KB) and plenty of ordinary functions - 0x800A818C is lui/lw/lw/lw/jr, and
  its 24-byte length matches the emulator's traced basic block exactly.
* MIPS16e: a large part of the body. The tells are basic blocks 2, 4 and 6
  bytes long on 2-byte boundaries, and code pointers carrying bit 0, the
  ISA-mode bit (Register_netisr fun = 0x800BFA79, $ra = 0x8016E9B7).

Why MIPS16e rather than microMIPS:

* $ra = 0x8017A6E7 is produced exactly by the MIPS16e JALRC $ra,$v0 (halfword
  0xEAC0) at 0x8017A6E4; $ra = 0x8016E9B7 by the 4-byte MIPS16e JAL at
  0x8016E9B0 plus its 2-byte delay slot.
* 28.5%% of the image's 3674 ISA-bit code pointers land on a MIPS16e
  SAVE / EXTEND+SAVE prologue, against a 0.49%% random-address control; 46.9%% of
  MIPS16e JAL targets land on SAVE prologues, against 0.1%% under the microMIPS
  reading. The halfword 0x64E3 (MIPS16e SAVE) occurs 1077 times.
* Unicorn's default MIPS32 core has no microMIPS support whatsoever, yet it
  executes thousands of these blocks correctly.

So in Ghidra: import as MIPS:LE:32:default, disassemble at 0x80000224 as plain
MIPS32, and set ISA_MODE = 1 per function - only on ranges that refuse to decode
and that are reached through an odd-valued pointer. Do not set it globally.
IPL and MBoot are ordinary MIPS32 throughout and need none of this.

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
