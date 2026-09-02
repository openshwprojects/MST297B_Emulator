#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
MStar MST297B (MIPS32 LE) firmware re-hosting -> UART serial boot log.

Executes the firmware's real MIPS instructions under Unicorn and captures
everything written to the SoC UART transmit register.

Scope: this is firmware re-hosting, not a hardware-accurate simulation of the
SoC. No public machine model of the MST297B exists and its DDR / tuner / demod
blocks are undocumented. The CPU is faithful (every instruction really runs);
the peripherals are stubs sufficient to keep the boot path alive.

What the harness had to work out about this image:
  * MIPS32 little-endian. Reset stub at 0xBFC00000 jumps to 0x94000600, so the
    mask ROM stages flash into on-chip SRAM at phys 0x14000000. Unicorn's MIPS
    applies the fixed KSEG translation, so all mem_map calls use PHYSICAL
    addresses (0x8/0x9/0xB xxxxxxx -> & 0x1FFFFFFF).
  * putchar lives at 0x94000CB0: spin on LSR 0xBF201328 bit 0x20, then store
    the character to THR 0xBF201300. That is the UART tap.
  * MIU0 memory-BIST status is polled at 0xBF2025C0: bit15 = done,
    bits 0x6000 = error. Must report done-and-clean or the IPL prints
    "BIST0_FAIL" and parks in an infinite loop.
  * Unknown status registers must not read back as a constant, or the firmware
    wedges in wait-for-bit loops; after a few reads with no intervening write a
    register starts alternating all-ones/zero, satisfying both polarities.
  * CP0 Count is not implemented by this Unicorn build; reads fault, so they
    are rewritten on-fault into a load from a synthetic free-running counter.
  * U-Boot's get_timer() reads a global bumped by the timer ISR. With no
    interrupt model it never advances and udelay() spins forever, so on such a
    wedge the harness advances that global directly -- what the ISR would do.
  * The kernel image is a plain LZMA stream behind a 0xDEADBEEF header at flash
    offset 0x32000: {magic, comp size, load 0x80000180, entry 0x80000224,
    data offset 0x3201C, read buffer 0x80B00000, workspace 0x81000000}.
  * Unicorn quirks worked around: mem_map() inside a mem-invalid hook crashes
    the core; writing a large buffer from inside an MMIO callback does too (so
    flash DMA is queued and applied at a slice boundary); emu_start(timeout=)
    can crash natively; count= expiry surfaces as a spurious
    UC_ERR_READ_UNMAPPED, distinguished from a real fault by whether the
    mem-invalid hook actually fired. And mem_write() does NOT invalidate
    already-translated blocks, so every code patch must be followed by
    ctl_flush_tb() or it silently has no effect.

Where this stops, and why
-------------------------
Execution reaches eCos, answers the application's own SPI-flash probe
("Flash is detected (0x0D00, 0x5E, 0x40, 0x16)") and then stops on an indirect
call through an uninitialised global function pointer: the MIPS16e JAL at
0x8016E9B0 dispatches on a value loaded from a GP-relative global that nothing
ever wrote, so the target is 0. Depending on which flash type the probe reports,
that either trips the harness's own null-execution hook (a clean stop with
$ra = 0x8016E9B7) or faults inside Unicorn while it tries to translate address 0.
The call happens with a1 = a DRAM buffer and a2 = 0x1000, so the missing pointer
is most likely a flash read/DMA callback that a driver never registered.
-nullret parks a return stub at address 0 so such a call returns 0 to its caller
instead of ending the run.

An earlier version of this file blamed the stop on microMIPS and concluded that
going further needed qemu-system-mipsel. Both halves of that are wrong, and the
reasoning is recorded here so it is not repeated:

  * The 16-bit half of this image is MIPS16e, not microMIPS. $ra = 0x8017A6E7
    is produced exactly by the MIPS16e JALRC $ra,$v0 (halfword 0xEAC0) at
    0x8017A6E4, and $ra = 0x8016E9B7 by the 4-byte MIPS16e JAL at 0x8016E9B0
    plus its 2-byte delay slot. Statistically: 28.5% of the image's 3674
    ISA-bit code pointers land on a MIPS16e SAVE / EXTEND+SAVE prologue against
    a 0.49% random-address control, and 46.9% of MIPS16e JAL targets land on
    SAVE prologues against 0.1% under the microMIPS reading. The halfword
    0x64E3 (MIPS16e SAVE) alone occurs 1077 times in the image.
  * The application is therefore MIXED-ISA: classic MIPS32 for the entry at
    0x80000224, the exception vectors and plenty of ordinary leaf functions
    (0x800A818C is lui/lw/lw/lw/jr, and its 24-byte length matches the traced
    basic block exactly), plus a large MIPS16e body.
  * Unicorn is not failing to decode any of it. The default core has no
    microMIPS support at all, decodes odd-PC code as MIPS16e, and runs thousands
    of such blocks correctly before the stop. Do not "fix" this with -cpu: 24KEC
    wedges during MBoot at 2235 bytes, well short of the default core's 5291.
  * The real blocker had been the SPI-flash model: ISP_DATA was pointed at
    0x1F001054, which is a ready flag, so the flash-ID probe read back the
    generic stub's alternating pattern (0xFF, 0x00, 0xFF) and the whole ISP
    responder was additionally disabled (ISP_MODEL = False). Correcting the
    register and enabling the model is what moved the boot past flash
    detection -- more peripheral modelling, exactly what had been ruled out.

Usage:  python mst297b_emu.py [wall-seconds] [-img FILE] [-noflash] [-cpu MODEL]
                             [-flashid AABBCC] [-nullret] [-nullretv N] [-blk]
"""
import os, sys, struct, time, collections, re, zlib
from unicorn import *
from unicorn.mips_const import *
from capstone import *

# Default flash image. -img FILE points the emulator at a different dump, so
# several flashes can be booted through the same build (see selftest.py).
IMG = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                   "Manta_DVBT2_DVBT018.bin")

START_VA = 0x94000000
SRAM_PHYS, SRAM_SIZE = 0x14000000, 0x00400000     # image / on-chip SRAM
DRAM_PHYS, DRAM_SIZE = 0x00000000, 0x10000000     # DRAM window
SR2_PHYS,  SR2_SIZE  = 0x10000000, 0x04000000     # boot SRAM (0xB2000000)
MMIO_PHYS, MMIO_SIZE = 0x1F000000, 0x00400000     # RIU peripherals
FLASH_XIP_PHYS, FLASH_XIP_SIZE = 0x0F000000, 0x01000000   # SPI-flash XIP window

UART_THR, UART_LSR = 0x1F201300, 0x1F201328
BIST0_STATUS = 0x1F2025C0

# SoC identity register. Read by MDrv_SYS_GetChipID during SysInit; on the
# generic stub it reads back as all-ones and the application rejects it, then
# prints its own expectation -- "** Chip type:ffff lib chip type:d0 **" -- which
# is where the value below comes from. Answering it silences Wrong Chip ID,
# Wrong Dolby Version, Auth NG and the Wrong msAPI_xc.a version banner, and
# lets SysInit continue instead of taking its error path.
CHIPID_REG, CHIPID_VALUE = 0x1F003C00, 0x00D0

TIMER_PHYS, TIMER_SIZE = 0xFFFF9000, 0x1000
TIMER_IMM  = 0x9000               # lw rt, 0x9000($zero) -> 0xFFFF9000
TIMER_STEP = 0x1000

POLL_THRESHOLD = 6
SLICE = 20_000_000

# instruction encodings used for patching
I_JR_RA  = 0x03E00008
I_NOP    = 0x00000000
I_LW_V0_V0 = 0x8C420000           # lw $v0, 0($v0)
NULL_STUB_LEN = 12                # bytes of -nullret return stub at address 0

md = Cs(CS_ARCH_MIPS, CS_MODE_MIPS32 + CS_MODE_LITTLE_ENDIAN)
def v2p(va): return (va & 0x1FFFFFFF) if 0x80000000 <= va <= 0xBFFFFFFF else va


class Riu:
    def __init__(self):
        self.store = {}
        self.rsw = collections.Counter()      # reads since last write, per reg
        self.serial = bytearray()
        self.nreads = self.nwrites = 0
        self.line = bytearray()               # current serial line, for the flash shim
        self.flash = None                     # image bytes, when the shim is enabled
        self.last_dest = 0x80B00000
        self.dmas = []
        self.pending_dma = []
        self.rring = collections.deque(maxlen=96)
        self.spi_cmd = 0
        self.spi_addr = 0                  # latched flash address for READ
        self.spi_stream = None             # offset of an in-progress READ
        self.spi_rx = collections.deque()
        self.spi_latch = 0xFF
        self.spi_serving = False
        self.spi_cs = False
        self.spi_armed = False
        self.need_flush = False
        self.rx = collections.deque()      # simulated console input
        self.key_trigger = None            # output text that fires injection
        self.key_payload = b''             # bytes fed to the UART receiver
        self.key_fired = False
        self.sink = open('serial.log','wb')

    def _flash_shim(self, uc):
        """Service the firmware's SPI-flash reads out of the image file.

        The SPI controller is not modelled, so raw_read()/spi_rdc() land in DRAM
        as zeros and every downstream offset is garbage. The firmware logs each
        read as `spi_rdc <dest> <offset> <size>`, so parse that and place the
        real bytes where the driver was supposed to DMA them.
        """
        try:
            text = self.line.decode('latin-1')
        except Exception:
            return
        m = re.search(r'spi_rdc\s+0x([0-9A-Fa-f]+)\s+0x([0-9A-Fa-f]+)\s+0x([0-9A-Fa-f]+)', text)
        if m:
            dest, off, size = (int(g, 16) for g in m.groups())
            self.last_dest = dest
        else:
            m = re.search(r'offset\s+0x([0-9A-Fa-f]+),\s*size\s+0x([0-9A-Fa-f]+)', text)
            if not m:
                return
            off, size = (int(g, 16) for g in m.groups())
            dest = self.last_dest
        if off >= len(self.flash) or size == 0 or size > 0x800000:
            return
        # Do NOT mem_write() here: this runs inside an MMIO callback, and
        # writing large buffers from inside a callback destabilises the Unicorn
        # core (same reentrancy hazard as mem_map()). Queue it and stop the
        # current slice; the run loop performs the copy and resumes, so the
        # data is in place before the firmware reads it.
        self.pending_dma.append((dest, off, size))
        uc.emu_stop()

    # ---- MStar ISP (SPI-flash) controller ---------------------------------
    # Protocol recovered by tracing the driver's own register accesses:
    #   0x1F001000 <- 0xAAAA / 0x5555   unlock / lock the ISP block
    #   0x1F0010A8 <- 0x3333 / 0x2222   chip-select assert / deassert
    #   0x1F001004 or 0x1F001010 <- cmd SPI command opcode
    #   0x1F001030 <- 1                 shift one byte in
    #   0x1F001014 ->                   the byte just shifted in
    #   0x1F001054/58/5C ->             ready/done/idle flags, NOT data
    # and, for a sequential read (this is how the app loads its environment):
    #   0x1F001008 <- addr & 0xFFFF     address, low half
    #   0x1F00100C <- addr >> 16        address, high half
    #   0x1F001004 <- 0x03              READ; this path drives CS itself
    #   0x1F001030 <- 1 / read 0x1F001014, repeated once per byte
    ISP_UNLOCK, ISP_CS   = 0x1F001000, 0x1F0010A8
    ISP_CMD_A, ISP_CMD_B = 0x1F001004, 0x1F001010
    ISP_ADDR_LO          = 0x1F001008     # flash address, bits 15:0
    ISP_ADDR_HI          = 0x1F00100C     # flash address, bits 31:16
    ISP_SHIFT, ISP_DATA  = 0x1F001030, 0x1F001014
    CMD_READ, CMD_RDSR, CMD_RDID = 0x03, 0x05, 0x9F
    # Which register actually returns the shifted-in byte was settled by tracing
    # the app's own RDID transaction (CS 0x3333 / opcode 0x9F / three shifts):
    # the three bytes it printed matched the values read from 0x1F001014 in
    # order, while 0x1F001054 returned the ready flag's alternating pattern.
    # 0x1F001054 / 0x1F001058 / 0x1F00105C are status polls, not data.
    # The board's real part, identified from the physical chip with
    # NeoProgrammer, is a Zbit ZB25VQ32 (32 Mbit = 4 MiB, matching the dump).
    # This firmware knows it: it answers
    #   "Flash is detected (0x0D00, 0x5E, 0x40, 0x16)".
    # Override with -flashid AABBCC to see how it reacts to other parts (a
    # Macronix C22016, for instance, is also accepted, as type 0x0101).
    JEDEC_ID = (0x5E, 0x40, 0x16)

    # Answer ONLY the JEDEC read-ID transaction, and only while chip-select is
    # asserted.
    #
    # 0x1F001004 IS an opcode register, contrary to what an earlier comment here
    # claimed: the app-phase trace shows 0x05 (RDSR) written to it, twice, ahead
    # of the read-ID transaction, so this controller evidently drives chip-select
    # itself for short status commands. It is left unmodelled all the same --
    # answering RDSR as well as RDID is not needed to get past flash detection,
    # and an earlier, broader model that did intercept it hijacked MBoot's own
    # use of the block and spun forever at 0x8312DA48. Keeping the override
    # narrow (RDID only, post-handoff) cannot disturb any other user of the
    # controller: with it enabled the MBoot phase is byte-for-byte unchanged.
    ISP_MODEL = True          # armed only after the eCos handoff (see spi_armed)

    def _isp_command(self, cmd):
        self.spi_cmd = cmd
        if cmd == self.CMD_RDID and self.spi_cs and self.spi_armed:
            self.spi_rx.clear()
            self.spi_stream = None
            self.spi_rx.extend(self.JEDEC_ID)

    def _isp_command_a(self, cmd):
        """Commands issued through ISP_CMD_A, which drives chip-select itself.

        Recovered by tracing the application's own accesses (see the READ
        sequence above). Only answered after the eCos handoff, because MBoot
        drives this same block and relies on the generic stub's behaviour.
        """
        self.spi_cmd = cmd
        if not self.spi_armed:
            return
        if cmd == self.CMD_RDSR:
            # Status: not busy, not write-protected. The generic stub's
            # alternating pattern reads back as "busy forever" half the time.
            self.spi_rx.clear()
            self.spi_stream = None
            self.spi_rx.append(0x00)
        elif cmd == self.CMD_READ and self.flash:
            # Sequential read from the latched address. The application streams
            # whole sectors out a byte at a time, so serve it from the image
            # rather than trying to model a DMA.
            self.spi_rx.clear()
            self.spi_stream = self.spi_addr % len(self.flash)

    def read(self, uc, off, size, _u=None):
        addr = MMIO_PHYS + off
        self.nreads += 1
        a = addr & ~1
        # LSR: THRE|TEMT always set (Tx ready), bit0 = Data Ready, which is what
        # U-Boot's tstc() tests. RBR shares the THR address; reads pop the queue.
        if a == (UART_LSR & ~1):
            # tstc() polls here, so this is the natural place to pick up real
            # keystrokes: whatever was typed becomes readable on the next poll.
            # Only after the autoboot keypress has landed: before that the
            # firmware is still in the IPL/U-Boot startup path and would eat
            # the typed characters long before a prompt exists.
            if console.enabled and self.key_fired and not self.rx:
                typed = console.poll()
                if typed:
                    self.rx.extend(typed)
            dr = 0x01 if self.rx else 0x00
            if dr and getattr(self, 'dbg_rx', False):
                self.lsr_dr_hits = getattr(self, 'lsr_dr_hits', 0) + 1
                if self.lsr_dr_hits <= 5:
                    print("\n[dbg] tstc() saw Data Ready (queue=%r)" % bytes(self.rx))
            return 0x60 | dr
        if a == (UART_THR & ~1):
            b = self.rx.popleft() if self.rx else 0
            if getattr(self, 'dbg_rx', False) and b:
                print("\n[dbg] getc() consumed %r, queue now %r"
                      % (bytes([b]), bytes(self.rx)))
            return b
        if a == BIST0_STATUS:    return 0x8000    # BIST done, no error
        if a == CHIPID_REG:      return CHIPID_VALUE
        # Only override the ISP data register while we are actually serving a
        # recognised command's response. U-Boot's own SPI code polls this same
        # register for other purposes and relies on the alternating fallback;
        # returning a constant here makes it spin forever.
        if self.ISP_MODEL and addr == self.ISP_DATA and self.spi_serving:
            self.rring.append(('R', addr, self.spi_latch))
            return self.spi_latch
        n = self.rsw[addr]; self.rsw[addr] = n + 1
        v = self.store.get(addr, 0) if n < POLL_THRESHOLD else (
            0xFFFFFFFF if (n & 1) else 0x00000000)
        self.rring.append(('R', addr, v))
        return v

    def write(self, uc, off, size, value, _u=None):
        addr = MMIO_PHYS + off
        self.nwrites += 1
        if UART_THR <= addr <= UART_THR + 3:
            b = value & 0xFF
            self.serial.append(b)
            self.sink.write(bytes((b,))); self.sink.flush()
            # Echo the byte raw. Going through sys.stdout's text layer would
            # translate the firmware's LF into CR LF on Windows, turning its
            # CR LF into CR CR LF and double-spacing the whole boot log.
            out = bytes((b,)) if (9 <= b < 127 or b in (10, 13)) else b'\\x%02x' % b
            sys.stdout.flush()
            sys.stdout.buffer.write(out)
            sys.stdout.buffer.flush()
            if b in (10, 13):
                # U-Boot's own flash detection works fine on the default stub
                # and is thrown off by a synthetic ID (its env address moved to
                # 0xFFFFE000 and the boot regressed). Only answer the JEDEC
                # probe once control has passed to the application.
                if b'Starting application at' in bytes(self.line):
                    self.spi_armed = True
                    self.need_flush = True
                    print("\n[isp] JEDEC read-ID responder armed (post-handoff)")
                if self.flash is not None and self.line:
                    self._flash_shim(uc)
                self.line = bytearray()
            else:
                self.line.append(b)
                # Feed simulated keystrokes as soon as the trigger text appears.
                # This must run on the partial line, not at end-of-line: the
                # autoboot countdown polls for a key while it is still printing,
                # so waiting for the newline would be too late.
                if (self.key_trigger and not self.key_fired
                        and self.key_trigger in bytes(self.line)):
                    self.key_fired = True
                    self.rx.extend(self.key_payload)
                    print("\n[input] trigger %r seen -> injecting %r"
                          % (self.key_trigger.decode(), bytes(self.key_payload)))
            return
        self.store[addr] = value & 0xFFFFFFFF
        self.rsw[addr] = 0
        if 0x1F001000 <= addr < 0x1F002000:
            self.rring.append(('W', addr, value & 0xFFFFFFFF))
            v16 = value & 0xFFFF
            if not self.ISP_MODEL:
                pass
            elif addr == self.ISP_CS and v16 in (0x3333, 0x2222):
                self.spi_cs = (v16 == 0x3333)        # 0x3333 assert, 0x2222 release
                self.spi_rx.clear(); self.spi_cmd = 0
                self.spi_latch = 0xFF; self.spi_serving = False
            elif addr == self.ISP_CMD_B:             # opcode register (post-CS)
                self._isp_command(value & 0xFF)
            elif addr == self.ISP_CMD_A:             # opcode register (auto-CS)
                self._isp_command_a(value & 0xFF)
            elif addr == self.ISP_ADDR_LO:
                self.spi_addr = (self.spi_addr & 0xFFFF0000) | v16
            elif addr == self.ISP_ADDR_HI:
                self.spi_addr = (self.spi_addr & 0x0000FFFF) | (v16 << 16)
            elif addr == self.ISP_SHIFT:
                if self.spi_rx:
                    self.spi_latch = self.spi_rx.popleft()
                    self.spi_serving = True
                elif self.spi_stream is not None:
                    self.spi_latch = self.flash[self.spi_stream % len(self.flash)]
                    self.spi_stream += 1
                    self.spi_serving = True
                else:
                    self.spi_serving = False

class ConsoleInput:
    """Real console input for the emulated UART receiver.

    Two sources, picked automatically:
      * attached to a terminal -> live keystrokes via msvcrt.kbhit()/getch(),
        which never block, so the emulator keeps running while you think;
      * stdin redirected from a pipe or file -> that text is fed in one byte at
        a time, which gives scripted sessions for free:
            echo printenv | run_console.bat

    Newlines are converted to CR because that is what the firmware's line
    editor expects (and CR is the key that aborts autoboot in the first place).
    """
    THROTTLE = 0x3F           # only probe the keyboard every 64th LSR read

    # Windows hands back special keys as a two-byte sequence: a 0x00 or 0xE0
    # prefix followed by a scan code. This U-Boot has command-line editing and
    # understands ANSI escapes (verified: ESC[A recalls the previous command),
    # so translate rather than injecting the raw scan code as garbage.
    # Backspace needs no mapping -- Windows sends 0x08, which U-Boot erases on.
    WIN_SPECIAL = {
        b'H': b'\x1b[A',      # up      -> history back
        b'P': b'\x1b[B',      # down    -> history forward
        b'M': b'\x1b[C',      # right
        b'K': b'\x1b[D',      # left
        b'G': b'\x1b[H',      # home
        b'O': b'\x1b[F',      # end
        b'S': b'\x1b[3~',     # delete
    }

    def __init__(self):
        self.enabled = False
        self.tty = False
        self.script = b''
        self.n = 0
        self._getch = None

    def start(self):
        self.enabled = True
        try:
            self.tty = sys.stdin.isatty()
        except Exception:
            self.tty = False
        if self.tty:
            try:
                import msvcrt
                self._getch = msvcrt
            except ImportError:
                self._getch = None
                print("[console] no msvcrt (not Windows); live typing unavailable")
        else:
            data = sys.stdin.buffer.read()
            self.script = data.replace(b'\r\n', b'\r').replace(b'\n', b'\r')
            print("[console] %d bytes of scripted input queued" % len(self.script))

    def poll(self):
        """Bytes typed since the last call; never blocks."""
        if not self.enabled:
            return b''
        if self.tty:
            self.n += 1
            if self.n & self.THROTTLE:
                return b''
            if self._getch is None:
                return b''
            out = b''
            while self._getch.kbhit():
                ch = self._getch.getch()
                if ch == b'\x03':                  # Ctrl-C should still quit
                    raise KeyboardInterrupt
                if ch in (b'\x00', b'\xe0'):       # special key: read scan code
                    out += self.WIN_SPECIAL.get(self._getch.getch(), b'')
                    continue
                if ch == b'\n':
                    ch = b'\r'
                out += ch
            return out
        if self.script:                            # scripted: one byte at a time
            out, self.script = self.script[:1], self.script[1:]
            return out
        return b''


console = ConsoleInput()
riu = Riu()
timer = [0]
def timer_read(uc, off, size, _u=None):
    timer[0] = (timer[0] + TIMER_STEP) & 0xFFFFFFFF
    return timer[0]
def timer_write(uc, off, size, value, _u=None): pass

pending_fault = [None]
def hook_mem_invalid(uc, access, address, size, value, user):
    pending_fault[0] = (access, address)      # never mem_map() in here
    return False

mapped = []
null_hit = []
# -nullret: value handed back to the caller when the firmware calls through a
# NULL function pointer, or None to halt on it (the default). NULLRET_MAX caps
# how many such calls are absorbed before giving up, so a firmware that spins
# on a missing callback still terminates.
NULLRET = [None]
NULLRET_MAX = 512
null_giveup = [False]      # cap reached: absorbing is getting nowhere
null_wild = []             # execution in the null page that is NOT the stub
blk_ring = collections.deque(maxlen=64)
def automap(uc, addr):
    base = addr & ~0xFFFFF
    if base + 0x100000 > 0x1_0000_0000: return False
    try:
        uc.mem_map(base, 0x100000); mapped.append(base); return True
    except UcError:
        return False

ENV_OFFSETS, ENV_SIZE = (0x3FE000, 0x3FF000), 0x1000

def patch_bootdelay(data, digit):
    """Set bootdelay in both environment copies and repair their CRC32.

    Layout: 4-byte little-endian CRC32 followed by NUL-separated key=value
    entries; the checksum covers the rest of the sector. Only a single digit is
    substituted so every offset after it stays put.
    """
    if len(digit) != 1 or not digit.isdigit():
        print("[env] -bootdelay wants a single digit 0-9; ignoring %r" % digit)
        return data
    buf = bytearray(data)
    done = []
    for base in ENV_OFFSETS:
        sector = buf[base:base + ENV_SIZE]
        old, new = b'bootdelay=0\x00', b'bootdelay=' + digit.encode() + b'\x00'
        if old not in sector:
            continue
        sector = bytearray(sector.replace(old, new))
        crc = zlib.crc32(bytes(sector[4:ENV_SIZE])) & 0xFFFFFFFF
        sector[0:4] = struct.pack('<I', crc)
        buf[base:base + ENV_SIZE] = sector
        done.append("0x%06X (crc -> 0x%08X)" % (base, crc))
    if done:
        print("[env] bootdelay=%s patched in %s" % (digit, ", ".join(done)))
    else:
        print("[env] no 'bootdelay=0' found; environment left alone")
    return bytes(buf)

# The application's 16-bit (MIPS16e) code is entered by jumping to an address
# with bit 0 set; the CPU keeps that mode until it is switched back. Unicorn
# derives the mode of an emu_start() from bit 0 of the address it is given, but
# reg_read(UC_MIPS_REG_PC) hands the PC back with bit 0 STRIPPED. The run loop
# below stops every SLICE instructions and restarts from that value, so any
# slice boundary landing inside 16-bit code silently resumes it as MIPS32 --
# which is what produced the "native crash inside Unicorn" (Unicorn faults in
# its own translator on the mis-decoded block, so it cannot be caught).
#
# There is no way to ask Unicorn for the current ISA mode, so this reconstructs
# it. An address that is 2-mod-4 can only be 16-bit, which is exact. For
# 4-aligned addresses inside the application's 16-bit range the mode is
# genuinely ambiguous, so ISA16_RANGE is a heuristic: the eCos body above
# ISA16_LO is overwhelmingly MIPS16e, while the vectors, HAL and kernel below it
# are classic MIPS32 and must not be touched.
ISA16_LO, ISA16_HI = 0x80009000, 0x80FFFFFF

def resume_pc(uc):
    """PC to restart emu_start() with, ISA-mode bit restored."""
    pc = uc.reg_read(UC_MIPS_REG_PC)
    if pc & 2:                                   # 2-mod-4: certainly 16-bit
        return pc | 1
    if ISA16_LO <= pc <= ISA16_HI:
        return pc | 1
    return pc

def rd32(uc, va):
    return struct.unpack('<I', bytes(uc.mem_read(v2p(va), 4)))[0]

def patch_count_site(uc, va):
    """Rewrite `mfc0 rt,$9` into a load from the synthetic counter."""
    try: w = rd32(uc, va)
    except UcError: return False
    if (w >> 26) != 0x10 or ((w >> 21) & 0x1f) or ((w >> 11) & 0x1f) != 9 or (w & 7):
        return False
    rt = (w >> 16) & 0x1f
    uc.mem_write(v2p(va), struct.pack('<I', 0x8C000000 | (rt << 16) | TIMER_IMM))
    uc.ctl_flush_tb()          # mem_write alone does NOT invalidate cached TBs
    return True

def step_trace(uc, n=400):
    """Single-step n instructions, return the PCs visited."""
    seq, pc = [], uc.reg_read(UC_MIPS_REG_PC)
    for _ in range(n):
        try: uc.emu_start(pc, 0xFFFFFFF0, timeout=0, count=1)
        except UcError: pass
        pc = uc.reg_read(UC_MIPS_REG_PC)
        seq.append(pc)
    return seq

def clusters_of(pcs, gap=8):
    out, cur = [], [pcs[0]]
    for a in pcs[1:]:
        if a - cur[-1] <= gap: cur.append(a)
        else: out.append(cur); cur = [a]
    out.append(cur)
    return out

TICK = 0x00100000        # how far to advance the timer per injection

def inject_timer_tick(uc, pcs):
    """Break a `while (get_timer() - t0 < delay);` wedge.

    get_timer() reads a global that the timer ISR increments; with no interrupt
    model it never advances. Rather than rewriting the accessor (it is a plain
    load-global helper shared by other callers, and forcing a counter into it
    corrupts them), advance the global itself -- which is exactly what the ISR
    would have done.

    The loop body contains `lw $v0,($v0)`, and at that instruction $v0 still
    holds the address of the counter, so single-step onto it and bump the value
    it is about to read.
    """
    # Require the full accessor shape `lw $v0,($v0); jr $ra`. Matching a bare
    # `lw $v0,($v0)` also hits table lookups (e.g. crc32's), and bumping what
    # those are about to read corrupts the table instead of a timer.
    targets = [va for va in sorted(set(pcs))
               if _safe_rd32(uc, va) == I_LW_V0_V0
               and _safe_rd32(uc, va + 4) == I_JR_RA]
    if not targets:
        return False
    tva = targets[0]
    for _ in range(4000):                      # run up to the load
        pc = uc.reg_read(UC_MIPS_REG_PC)
        if pc == tva:
            break
        try:
            uc.emu_start(pc, 0xFFFFFFF0, timeout=0, count=1)
        except UcError:
            pass
    else:
        return False
    ptr = uc.reg_read(UC_MIPS_REG_V0)          # address of the timer global
    cur = _safe_rd32(uc, ptr)
    if cur is None:
        return False
    try:
        uc.mem_write(v2p(ptr), struct.pack('<I', (cur + TICK) & 0xFFFFFFFF))
    except UcError:
        return False
    print("\n[tick] timer global 0x%08x: 0x%08x -> 0x%08x"
          % (ptr, cur, (cur + TICK) & 0xFFFFFFFF))
    return True

def _safe_rd32(uc, va):
    try:
        return rd32(uc, va)
    except UcError:
        return None

I_LW_T1_A3    = 0x8CE90000        # lw    $t1, 0($a3)
I_ADDIU_A0_M1 = 0x2484FFFF        # addiu $a0, $a0, -1

def bypass_runaway_crc32(uc, pcs):
    """Escape U-Boot's crc32() when it is called with a garbage length.

    The kernel image header is read through the stubbed SPI-flash controller,
    so the length comes back as ~4 GiB and the word loop
    (`lw $t1,($a3)` / `addiu $a0,$a0,-1`) walks the entire address space.
    Recognise that loop and retire it by zeroing its counters, letting the CRC
    comparison fail normally -- which produces the next real log messages.
    """
    body = {_safe_rd32(uc, va) for va in set(pcs)}
    if not (I_LW_T1_A3 in body and I_ADDIU_A0_M1 in body):
        return False
    words, rem = uc.reg_read(UC_MIPS_REG_A0), uc.reg_read(UC_MIPS_REG_A2)
    uc.reg_write(UC_MIPS_REG_A0, 0)          # word counter
    uc.reg_write(UC_MIPS_REG_A2, 0)          # trailing-byte counter
    print("\n[crc32] runaway checksum retired (word count was 0x%08x, rem 0x%08x)"
          % (words, rem))
    return True

def dump_command_table(uc, lo=0x03000000, hi=0x03800000):
    """Recover U-Boot's command list from memory.

    U-Boot keeps every command in a linker-built table of cmd_tbl_t:

        struct cmd_tbl_s {
            char *name; int maxargs; int repeatable;
            int (*cmd)(...); char *usage; char *help;  [char *complete]
        };

    The entries are contiguous, so scan 4-byte-aligned words for structs whose
    fields all look plausible -- a name pointer at a short identifier, a small
    maxargs, repeatable of 0/1, and a handler pointing into the text segment.
    This is the authoritative list: `help` itself is not registered in this
    build, so asking the shell would not work.
    """
    try:
        blob = bytes(uc.mem_read(lo, hi - lo))
    except UcError as e:
        print("[cmdlist] cannot read memory: %s" % e)
        return []

    def u32(off):
        return struct.unpack_from('<I', blob, off)[0]

    def cstr(va, limit=64):
        pa = v2p(va)
        if not (lo <= pa < hi):
            return None
        end = blob.find(b'\x00', pa - lo, pa - lo + limit)
        if end < 0:
            return None
        try:
            return blob[pa - lo:end].decode('ascii')
        except UnicodeDecodeError:
            return None

    ident = re.compile(r'^[a-zA-Z_][a-zA-Z0-9_.\-]{0,19}$')
    found = {}
    for off in range(0, len(blob) - 24, 4):
        maxargs, rep = u32(off + 4), u32(off + 8)
        if not (1 <= maxargs <= 32) or rep not in (0, 1):
            continue
        name_ptr, fn = u32(off), u32(off + 12)
        if not (0x80000000 <= name_ptr < 0x84000000):
            continue
        if not (0x83000000 <= fn < 0x83800000):
            continue
        name = cstr(name_ptr)
        if not name or not ident.match(name):
            continue
        usage = cstr(u32(off + 16), 200) or ''
        # keep the richest description seen for a given command
        if name not in found or len(usage) > len(found[name]):
            found[name] = usage

    if not found:
        print("[cmdlist] no command table found in 0x%08X..0x%08X" % (lo, hi))
        return []

    print("\n" + "=" * 70)
    print("U-Boot command table recovered from memory: %d commands" % len(found))
    print("=" * 70)
    for name in sorted(found):
        usage = found[name].split('\n')[0][:60]
        print("  %-18s %s" % (name, usage))
    return sorted(found)

def dump_ctx(uc, address, n=8):
    try:
        blob = bytes(uc.mem_read(v2p(address) - 4*n, 8*n))
        print("  disasm around 0x%08x:" % address)
        for ins in md.disasm(blob, address - 4*n):
            print("   0x%08x: %-8s %-26s%s" % (ins.address, ins.mnemonic, ins.op_str,
                                               " <==" if ins.address == address else ""))
    except Exception as e:
        print("  (no disasm: %s)" % e)

def main():
    # Take the wall-clock budget from the first numeric argument, whatever its
    # position, so flags may be passed in any order (float(sys.argv[1]) would
    # blow up on e.g. "-blk").
    budget = 3600.0 if '-console' in sys.argv else 240.0
    # Skip the value that belongs to a flag before trying to read it as the
    # budget: a JEDEC id like -flashid 5E4016 is valid float syntax (5e4016 ->
    # inf) and would otherwise silently become the wall-clock budget.
    VALUE_FLAGS = ('-img', '-cpu', '-bootdelay', '-key', '-keyat', '-cmd',
                   '-flashid', '-nullretv')
    args, i = sys.argv[1:], 0
    while i < len(args):
        if args[i] in VALUE_FLAGS:
            i += 2
            continue
        try:
            budget = float(args[i])
            break
        except ValueError:
            i += 1

    # -img FILE : boot a different flash dump. Everything downstream -- memory
    # map, SPI shim, environment patcher -- works off this one blob, so nothing
    # but the path changes per image.
    img = IMG
    if '-img' in sys.argv:
        idx = sys.argv.index('-img') + 1
        if idx < len(sys.argv):
            img = sys.argv[idx]
    if not os.path.exists(img):
        print("[image] not found: %s" % img)
        return 2
    data = open(img, "rb").read()
    print("[image] %s (%d bytes)" % (img, len(data)))

    # -bootdelay N : the stored environment has bootdelay=0, so U-Boot prints
    # the autoboot prompt but never waits and no keypress can reach it. Rewrite
    # it (in this in-memory copy only -- the file on disk is never touched) and
    # fix up the environment CRC32, which U-Boot verifies and would otherwise
    # reject, falling back to defaults.
    if '-bootdelay' in sys.argv:
        idx = sys.argv.index('-bootdelay') + 1
        digit = sys.argv[idx] if idx < len(sys.argv) else '3'
        data = patch_bootdelay(data, digit)

    # -flashid AABBCC : the three JEDEC bytes the emulated SPI controller hands
    # back for the app's RDID (0x9F) probe. The default is the real chip.
    if '-flashid' in sys.argv:
        idx = sys.argv.index('-flashid') + 1
        spec = sys.argv[idx] if idx < len(sys.argv) else ''
        spec = spec[2:] if spec.lower().startswith('0x') else spec
        if len(spec) == 6 and all(c in '0123456789abcdefABCDEF' for c in spec):
            riu.JEDEC_ID = tuple(int(spec[i:i+2], 16) for i in (0, 2, 4))
            print("[flash] RDID will report %s"
                  % " ".join("0x%02X" % b for b in riu.JEDEC_ID))
        else:
            print("[flash] -flashid wants six hex digits, e.g. 5E4016; ignoring %r" % spec)

    uc = Uc(UC_ARCH_MIPS, UC_MODE_MIPS32 + UC_MODE_LITTLE_ENDIAN)
    # The eCos application is compiled as microMIPS (2-byte-aligned blocks and
    # an odd $ra carrying the ISA-mode bit). The default core mis-handles the
    # ISA switch; P5600/I7200/74Kf implement both classic MIPS32 (needed by the
    # IPL and U-Boot) and the microMIPS ASE.
    if '-cpu' in sys.argv:
        import unicorn.mips_const as _mc
        idx = sys.argv.index('-cpu') + 1
        name = sys.argv[idx].upper() if idx < len(sys.argv) else ''
        const = getattr(_mc, 'UC_CPU_MIPS32_' + name, None)
        if const is None:
            valid = sorted(n[len('UC_CPU_MIPS32_'):] for n in dir(_mc)
                           if n.startswith('UC_CPU_MIPS32_') and not n.endswith('ENDING'))
            print("[cpu] unknown model %r; valid models: %s" % (name, ", ".join(valid)))
            return 2
        uc.ctl_set_cpu_model(const)
        print("[cpu] model set to %s" % name)
    uc.mem_map(SRAM_PHYS, SRAM_SIZE); uc.mem_write(SRAM_PHYS, data)
    uc.mem_map(DRAM_PHYS, DRAM_SIZE)
    uc.mem_map(SR2_PHYS, SR2_SIZE)
    # Memory-mapped SPI-flash XIP window. U-Boot prints "uboot held at
    # [8F000000~90000000]" -> virt 0x8F000000, phys 0x0F000000 (inside the DRAM
    # map). Overlay the real flash there, mirrored across the 16 MiB window, so
    # flash reads (e.g. the LZMA kernel source) return genuine image bytes.
    for off in range(FLASH_XIP_PHYS, FLASH_XIP_PHYS + FLASH_XIP_SIZE, len(data)):
        uc.mem_write(off, data[:min(len(data), FLASH_XIP_PHYS + FLASH_XIP_SIZE - off)])
    uc.mmio_map(MMIO_PHYS, MMIO_SIZE, riu.read, None, riu.write, None)
    uc.mmio_map(TIMER_PHYS, TIMER_SIZE, timer_read, None, timer_write, None)
    uc.hook_add(UC_HOOK_MEM_READ_UNMAPPED | UC_HOOK_MEM_WRITE_UNMAPPED |
                UC_HOOK_MEM_FETCH_UNMAPPED, hook_mem_invalid)
    # Virtual 0 maps to physical 0, which holds real DRAM here, so a call
    # through a null function pointer executes garbage instead of faulting.
    # Trap execution in the first page to catch it precisely. Range-limited,
    # so it costs nothing unless it actually happens.
    def _null_exec(u, addr, sz, x):
        ra = u.reg_read(UC_MIPS_REG_RA)
        if NULLRET[0] is None:                 # default: a NULL call is fatal
            null_hit.append((addr, ra))
            u.emu_stop()
            return
        if addr < NULL_STUB_LEN:               # our return stub: absorb it
            null_hit.append((addr, ra))
            if len(null_hit) >= NULLRET_MAX:
                null_giveup[0] = True
                u.emu_stop()
            return
        # Executing anywhere else in the first page means control reached low
        # memory some other way -- a wild jump into the DRAM alias of the app
        # image, not a call through a NULL pointer. Counting those as absorbed
        # calls inflates the tally and hides the real failure, so stop.
        null_wild.append((addr, ra))
        u.emu_stop()
    uc.hook_add(UC_HOOK_CODE, _null_exec, begin=0, end=0x0FFF)
    if '-blk' in sys.argv:
        # eCos lives at 0x800xxxxx-0x808xxxxx; U-Boot at 0x83xxxxxx. Limiting
        # the hook to this range keeps it dormant for the whole U-Boot phase.
        uc.hook_add(UC_HOOK_BLOCK, lambda u, a, sz, x: blk_ring.append((a, sz)),
                    begin=0x80000000, end=0x80FFFFFF)
    # On by default: without it every downstream flash offset is garbage and the
    # boot dead-ends long before eCos. Pass -noflash to disable.
    if '-noflash' not in sys.argv:
        riu.flash = data
        print("[flash shim] SPI reads serviced from the image file")

    # Console input simulation. -hitkey presses a key at the autoboot prompt;
    # -cmd TEXT types a command line after it (each entry gets a CR).
    # -console hands the UART receiver to the real keyboard (or to piped text).
    # It implies the autoboot keypress, otherwise the board boots into eCos
    # before you ever get a prompt to type at.
    if '-console' in sys.argv:
        console.start()
        if '-hitkey' not in sys.argv:
            sys.argv.append('-hitkey')

    if '-hitkey' in sys.argv or '-cmd' in sys.argv or '-keyat' in sys.argv:
        riu.key_trigger = b'Hit any key to stop autoboot'
        if '-keyat' in sys.argv:                   # inject at a different point
            riu.key_trigger = sys.argv[sys.argv.index('-keyat') + 1].encode()
        # Which byte to "press". MStar customised abortboot: it consumes the
        # character but only reacts to a particular one, so plain space (the
        # textbook "any key") is not enough. -key accepts a literal character
        # or a hex code, e.g. -key 0x03 for Ctrl-C.
        keyspec = '0x0d'          # CR: the only key MStar's abortboot acts on
        if '-key' in sys.argv:
            ki = sys.argv.index('-key') + 1
            if ki < len(sys.argv):
                keyspec = sys.argv[ki]
        if keyspec.lower().startswith('0x'):
            payload = bytearray([int(keyspec, 16) & 0xFF])
        else:
            payload = bytearray(keyspec.encode()[:1] or b' ')
        i = 0
        while i < len(sys.argv):
            if sys.argv[i] == '-cmd' and i + 1 < len(sys.argv):
                payload += sys.argv[i + 1].encode() + b'\r'
                i += 1
            i += 1
        riu.key_payload = bytes(payload)
        riu.dbg_rx = ('-dbgrx' in sys.argv)
        print("[input] will inject %r at the autoboot prompt" % riu.key_payload)
    # -nullret : do not halt when the firmware dispatches through a NULL
    # function pointer; return 0 to the caller and keep going. Exploratory --
    # it answers "is this missing callback fatal, or just another init the
    # firmware tolerates?" without having to identify the callback first.
    # -nullretv N implies -nullret and picks the value returned. Worth trying
    # both polarities: a driver entry point that returns 0 for "failed" will be
    # retried forever by its caller, while 1 ("ok") may let the caller move on.
    if '-nullretv' in sys.argv and '-nullret' not in sys.argv:
        sys.argv.append('-nullret')
    if '-nullret' in sys.argv:
        NULLRET[0] = 0
        if '-nullretv' in sys.argv:
            vi = sys.argv.index('-nullretv') + 1
            if vi < len(sys.argv):
                try:
                    NULLRET[0] = int(sys.argv[vi], 0) & 0xFFFF
                except ValueError:
                    print("[null] -nullretv wants an integer; using 0")
        # Park a real return sequence at address 0 rather than trying to catch
        # the call in a hook. Hooking is too late: the fault happens inside
        # Unicorn while it translates the null page, before any hook can run.
        # Physical 0..0x17F is below the application's load address (0x80000180)
        # so this overwrites nothing. Returning through $ra keeps that
        # register's ISA-mode bit, so a MIPS16e caller resumes as MIPS16e.
        uc.mem_write(0, struct.pack('<III',
                                    0x24020000 | NULLRET[0],   # li $v0, N
                                    I_JR_RA,                   # jr $ra
                                    I_NOP))                    # (delay slot)
        uc.ctl_flush_tb()
        print("[null] calls through NULL pointers will return %d and continue"
              % NULLRET[0])

    uc.reg_write(UC_MIPS_REG_SP, 0x8FF00000)
    uc.mem_write(0x14000c80, struct.pack('<II', I_JR_RA, I_NOP))   # usec delay -> ret



    print("=== MStar MST297B firmware re-hosted under Unicorn (MIPS32 LE) ===")
    print("=== UART TX tap: phys 0x%08x   wall budget: %.0fs ===" % (UART_THR, budget))
    print("--- serial output " + "-" * 52)

    pc, t0 = START_VA, time.time()
    patched = nmapped = repairs = 0
    reason = "?"
    hist = collections.deque(maxlen=5)

    while True:
        if time.time() - t0 > budget:
            reason = "wall-clock budget exhausted"; break

        pending_fault[0] = None
        try:
            uc.emu_start(pc, 0xFFFFFFF0, timeout=0, count=SLICE)
            pc = resume_pc(uc)
        except OSError as e:
            reason = "native crash inside Unicorn: %s" % e
            break
        except UcError as e:
            pc = resume_pc(uc)
            if patch_count_site(uc, pc):
                patched += 1; continue
            if pending_fault[0] is not None:
                _acc, addr = pending_fault[0]
                if TIMER_PHYS <= addr < TIMER_PHYS + TIMER_SIZE:
                    reason = "fault inside timer page 0x%08x" % addr; break
                if automap(uc, addr):
                    nmapped += 1; continue
                reason = "cannot map 0x%08x (pc=0x%08x): %s" % (addr, pc, e); break
            # hook never fired -> count-expiry artifact, treat as slice boundary

        # Perform any flash reads queued by the UART shim, now that we are
        # safely outside the MMIO callback.
        if riu.pending_dma:
            for dest, off, size in riu.pending_dma:
                blob = riu.flash[off:off + size]
                try:
                    uc.mem_write(v2p(dest), blob)
                    riu.dmas.append((dest, off, len(blob)))
                except UcError:
                    pass
            riu.pending_dma = []
            # The bytes just placed may be executed (kernel/app image), so drop
            # any translation blocks cached for that memory.
            uc.ctl_flush_tb()
            hist.clear()
            continue

        if null_giveup[0]:
            reason = ("%d calls through NULL function pointers absorbed and the "
                      "firmware is still not producing output (-nullret cap)"
                      % len(null_hit))
            break
        if null_wild:
            a, ra = null_wild[0]
            reason = ("execution reached low memory at 0x%08x (caller $ra=0x%08x)"
                      " -- a wild jump, not a call through NULL" % (a, ra))
            break

        if riu.need_flush:
            riu.need_flush = False
            uc.ctl_flush_tb()
            print("\n[tb] flushed translation cache at application handoff")
            continue

        # Trigger on lack of *serial* progress only. A stuck loop may still be
        # touching fresh memory each pass (a runaway crc32 does), so comparing
        # pc/mmio counters would never flag it.
        hist.append(len(riu.serial))
        if len(hist) == hist.maxlen and len(set(hist)) == 1:
            trace = step_trace(uc)
            # A long silent stretch is normal -- LZMA decompressing the kernel
            # runs for hundreds of millions of instructions. Only a loop cycling
            # through a handful of PCs is actually stuck; anything wider is real
            # work, so let it run and do not "repair" it (that corrupts data).
            if len(set(trace)) > 24:
                hist.clear()
                pc = resume_pc(uc)
                continue
            if bypass_runaway_crc32(uc, trace) or inject_timer_tick(uc, trace):
                repairs += 1
                hist.clear()
                pc = resume_pc(uc)
                continue
            if console.enabled:
                # An idle command prompt produces no output by definition, so
                # silence here is normal rather than a wedge. Keep the timer
                # repairs above (the boot needs them) but never give up; Ctrl-C
                # is how you leave an interactive session.
                hist.clear()
                pc = resume_pc(uc)
                continue
            reason = "wedged at pc=0x%08x (no serial output over %d slices)" % (pc, hist.maxlen)
            print("\n[wedge] %d unique PCs: %s" % (len(set(trace)),
                  ", ".join("0x%08x" % a for a in sorted(set(trace))[:16])))
            break

    el = time.time() - t0
    print("\n" + "-" * 70)
    if blk_ring:
        print("last %d basic blocks executed in the eCos range:" % len(blk_ring))
        for a, sz in list(blk_ring)[-24:]:
            print("   blk 0x%08x (%d bytes)" % (a, sz))
        last = blk_ring[-1][0]
        try:
            blob = bytes(uc.mem_read(v2p(last), blk_ring[-1][1] + 16))
            print("  disassembly of the final block:")
            for ins in md.disasm(blob, last):
                print("   0x%08x: %-8s %s" % (ins.address, ins.mnemonic, ins.op_str))
        except Exception as ex:
            print("  disasm failed:", ex)
    if null_hit and NULLRET[0] is None:
        a, ra = null_hit[0]
        print("stop: jumped through a NULL function pointer -> pc=0x%08x, caller $ra=0x%08x"
              % (a, ra))
    else:
        print("stop: %s" % reason)
    if null_hit and NULLRET[0] is not None:
        sites = sorted({"0x%08x" % r for _, r in null_hit})
        print("null calls absorbed: %d, from %d distinct caller(s): %s"
              % (len(null_hit), len(sites), ", ".join(sites[:12])))
    if null_wild:
        a, ra = null_wild[0]
        print("wild jump into low memory: pc=0x%08x, caller $ra=0x%08x" % (a, ra))
    print("pc=0x%08x  elapsed=%.1fs  cp0 sites patched=%d  pages mapped=%d  repairs=%d"
          % (uc.reg_read(UC_MIPS_REG_PC), el, patched, nmapped, repairs))
    print("mmio reads=%d writes=%d   serial bytes=%d"
          % (riu.nreads, riu.nwrites, len(riu.serial)))
    if riu.dmas:
        print("flash reads serviced: %d; last few: %s" % (len(riu.dmas),
              ", ".join("dest=0x%08x off=0x%x len=0x%x" % d for d in riu.dmas[-4:])))
    if mapped:
        lo, hi = min(mapped), max(mapped)
        print("auto-mapped %d pages, range 0x%08x..0x%08x; first few: %s"
              % (len(mapped), lo, hi, ", ".join("0x%08x" % b for b in mapped[:10])))
    dump_ctx(uc, uc.reg_read(UC_MIPS_REG_PC), n=2)
    # find the loop's backward branch + operands to understand the trip count
    pc0 = uc.reg_read(UC_MIPS_REG_PC)
    try:
        blob = bytes(uc.mem_read(v2p(pc0) - 0x80, 0x140))
        back = []
        for ins in md.disasm(blob, pc0 - 0x80):
            if ins.mnemonic in ('beq','bne','bnez','beqz','bgez','bltz','blez','bgtz','b','j')                and ins.op_str:
                tgt = ins.op_str.split()[-1]
                try:
                    t=int(tgt,0)
                    if t < ins.address:  # backward
                        back.append((ins.address, ins.mnemonic, ins.op_str))
                except: pass
        print("  backward branches near loop:")
        for a,m,o in back: print("   0x%08x: %s %s" % (a,m,o))
    except Exception as e:
        print("  branch scan failed:", e)
    RN={'a0':UC_MIPS_REG_A0,'a1':UC_MIPS_REG_A1,'a2':UC_MIPS_REG_A2,'a3':UC_MIPS_REG_A3,
        'v0':UC_MIPS_REG_V0,'v1':UC_MIPS_REG_V1,'s0':UC_MIPS_REG_S0,'s1':UC_MIPS_REG_S1,
        's2':UC_MIPS_REG_S2,'s3':UC_MIPS_REG_S3,'t0':UC_MIPS_REG_T0,'t1':UC_MIPS_REG_T1,
        't2':UC_MIPS_REG_T2,'t3':UC_MIPS_REG_T3,'ra':UC_MIPS_REG_RA}
    print("  regs:", " ".join("%s=0x%08x"%(k,uc.reg_read(v)) for k,v in RN.items()))
    if '-fn' in sys.argv:
        print("  --- enclosing function 0x8311c600..0x8311c790 ---")
        try:
            blob = bytes(uc.mem_read(v2p(0x8311c600), 0x190))
            for ins in md.disasm(blob, 0x8311c600):
                print("   0x%08x: %-8s %s" % (ins.address, ins.mnemonic, ins.op_str))
        except Exception as e:
            print("   dump failed:", e)
    riu.sink.flush()
    print("[serial log -> serial.log]")

    if '-cmdlist' in sys.argv:
        dump_command_table(uc)

if __name__ == "__main__":
    sys.exit(main() or 0)
