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
  * CP0 Count is present but frozen: mfc0 rt,$9 executes and returns 0 rather
    than faulting, mtc0 is swallowed, and Compare never matches. So there is no
    CP0 time base to build on, and no fault to hook either. An earlier version
    rewrote those reads into a load from a synthetic counter page at kseg3
    0xFFFF9000 -- an address Unicorn cannot map at all, which made the rewrite
    lethal on the rare occasion it fired. Both are gone.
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
Execution runs the whole of eCos's driver bring-up -- it answers the
application's SPI-flash probe ("Flash is detected (0x0D00, 0x5E, 0x40, 0x16)"),
passes the chip-identity check ("Auth OK"), binds the transport-stream front end
and initialises the USB host stack -- and then settles in the eCos IDLE LOOP at
0x800A5640:

    jal 0x800AB3A0        ; fetch the pending-work global at 0x8069EBDC
    bnez $v0, 0x800A5660  ; something to do -> return to the scheduler
    wait                  ; otherwise sleep until an interrupt arrives

By default nothing ever arrives, so the run ends after ~5.9 KB of log reporting
"eCos is idle". Every other thread is blocked on a timed alarm; only the idle
thread is runnable. Poking the pending-work global is not enough -- the idle
thread simply spins instead of sleeping -- so a real tick is required.

-irq supplies one, and takes the boot to roughly 29 KB. See the block comment on
arm_irq() for how the exception is synthesised and why CP0 Count has to be
shimmed at the same time. With it the log continues past USB into

    can't reset
    port 0 hcd not allocated!!!
    [FUNC MApi_DB_DFT_GetPCHIntf_CT] [pstIntf  0x802b1698]
    Reset TSP CPU fail          <- then repeats

and there it stops: the transport-stream processor's reset never completes
because the TSP block is not modelled, so the driver retries forever. That is
the current frontier, and it is a peripheral problem again rather than a timing
one. -irq is therefore experimental and off by default; the committed baseline
capture is the no-flags run.

-nullret parks a return stub at address 0 so that a call through a NULL function
pointer returns to its caller instead of ending the run. It is a diagnostic
only, and a weak one: eCos copies its exception vectors down to physical 0
during startup, so the stub is overwritten before the application runs. With the
ISA-mode tracking above in place the boot does not need it.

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
                             [-flashid AABBCC] [-nullret] [-nullretv N] [-irq] [-blk]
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
# below stops every SLICE instructions -- and whenever the CPU halts on a `wait`
# -- then restarts from that value, so a resume inside 16-bit code silently
# continues it as MIPS32. That is what produced the "native crash inside
# Unicorn": it faults in its own translator on the mis-decoded block, so the
# fault cannot be caught.
#
# Unicorn will not tell us the current ISA mode, so infer it from the shape of
# the blocks it reports, in decreasing order of strength:
#   * a block starting 2-mod-4 can only be 16-bit;
#   * a block whose length is not a multiple of 4 contains at least one 2-byte
#     instruction, so it is 16-bit;
#   * a 4-aligned block of at least 8 bytes whose length is a multiple of 4 is
#     taken as 32-bit. MIPS16e can produce such a block, but far less often.
# The flag is sticky and moves only on positive evidence.
#
# An earlier version of this simply OR-ed bit 0 for every address in the range
# below. That is load-bearing for the MIPS16e body -- dropping it entirely
# regresses the boot from 5886 to 5291 bytes -- but it also corrupts the classic
# MIPS32 code living in the same range. eCos's idle loop at 0x800A5640 is the
# case that matters:
#     jal 0x800AB3A0 ; bnez $v0,0x800A5660 ; wait ; lw $ra ; jr $ra
# is all MIPS32. Unicorn halts on the `wait`, emu_start returns PC = 0x800A565C,
# and the blanket rule resumed that as MIPS16e -- which wandered into address 0
# and was reported, misleadingly, as a call through a NULL function pointer.
ISA16_LO, ISA16_HI = 0x80009000, 0x80FFFFFF
isa16 = [False]

I_WAIT = 0x42000020        # MIPS32 `wait`; MIPS16e has no WAIT encoding at all
idle_halt = [0]            # times the CPU has halted on it
wait_halt = [False]        # did the slice just ended stop on one?

# --- -irq: a synthetic eCos system tick -------------------------------------
# eCos finishes driver bring-up and parks in Cyg_Thread::idle_thread_main with
# every other thread blocked on a timed alarm, so nothing more happens without a
# clock interrupt. Unicorn cannot deliver one: CP0 Count is frozen at 0, Compare
# never matches, Cause's writable mask excludes IP2..IP7, and UC_HOOK_INTR never
# fires. So the exception is synthesised instead.
#
# At a `wait` halt the run loop redirects execution to a small trampoline in a
# scratch page. The trampoline loads the interrupted PC into CP0 EPC, sets
# Status.EXL and jumps to the firmware's OWN general-exception vector at
# 0x80000180, which then dispatches normally. One instruction has to be patched:
# the vector computes its index from `mfc0 $v0,$13`, and Unicorn's Cause always
# reads 0, which would select IP2 (the MStar interrupt controller) instead of
# IP7 (the RTC). That read is rewritten into a load from IRQ_CAUSE_SLOT, so the
# pending set stays data rather than a hard-coded constant and other sources can
# be raised later.
IRQ_PHYS, IRQ_VA = 0x14400000, 0x94400000   # 1 page, just above the SRAM window
IRQ_EPC_SLOT   = IRQ_VA + 0x100             # interrupted PC, refreshed per tick
IRQ_CAUSE_SLOT = IRQ_VA + 0x104             # synthetic Cause
IRQ_CAUSE_IP7  = 0x00008000                 # IP7; (0x8000 & Status) >> 10 & 0x3F
                                            #  = 0x20, and the firmware's decode
                                            #  table at 0x80010744 maps 0x20 -> 5,
                                            #  its RTC vector
ECOS_VSR_CAUSE = 0x80010534                 # mfc0 $v0,$13 inside the vector
I_MFC0_V0_CAUSE = 0x40026800
ECOS_ERET      = 0x8001073C                 # the vector's eret (0x42000018)
ECOS_VSR_LO, ECOS_VSR_HI = 0x800103A0, 0x800105F0   # the vector's own code

# Once ticking, slices have to be short enough to be a usable time base: the
# drivers busy-wait for milliseconds at a time and never go idle again, so a
# 20M-instruction slice yields only a handful of ticks per minute.
SLICE_IRQ = 2_000_000
slice_count = [SLICE]

IRQ = [False]              # armed and usable
IRQ_WANT = [False]         # -irq given; arm as soon as the app is resident
irq_inflight = [False]
irq_count = [0]
irq_age = [0]              # slice boundaries since the in-flight tick started
irq_dropped = [0]          # in-flight ticks abandoned by the watchdog

# The in-flight latch is cleared by a hook on the vector's eret, but that eret
# is not guaranteed to run: if the tick makes a higher-priority thread runnable,
# eCos switches context inside the ISR and the interrupted thread's return
# happens much later, or on another path entirely. Without a watchdog the latch
# sticks and no further tick is ever delivered -- which is exactly what capped
# an earlier attempt at three ticks.
IRQ_INFLIGHT_MAX = 4


def _is_branch(w):
    """Is this MIPS32 word a branch or jump? Then the next PC is a delay slot."""
    if w is None:
        return True                     # unreadable: assume the worst
    op = w >> 26
    if op in (0x02, 0x03, 0x01):                    # j, jal, REGIMM
        return True
    if 0x04 <= op <= 0x07 or 0x14 <= op <= 0x17:    # beq/bne/blez/bgtz + likely
        return True
    if op == 0x11 and ((w >> 21) & 0x1f) == 0x08:   # bc1f / bc1t
        return True
    if op == 0x00 and (w & 0x3f) in (0x08, 0x09):   # jr, jalr
        return True
    return False


def _irq_done(uc, addr, size, user):
    """Hook on the vector's eret: the tick has been fully handled."""
    irq_inflight[0] = False
    irq_age[0] = 0


# --- CP0 Count / Compare shim ----------------------------------------------
# Unicorn freezes CP0 Count at 0: mfc0 rt,$9 executes and returns 0, mtc0 is
# swallowed, Compare never matches. eCos's hal_delay_us spins on it --
#     0x800A55F8  jal  0x800A5954      ; hal_clock_read: mfc0 $v0,$9
#     0x800A5600  beq  $s1,$v0,0x800A55F8
# -- so without a time base the first tick only relocates the hang into that
# four-instruction cycle.
#
# Shim it with hooks rather than by patching code: no self-modifying guest, no
# ctl_flush_tb, no scratch register to clobber. Each CP0 access is left to
# execute and the destination register is then overwritten by a hook placed on
# the FOLLOWING instruction.
#
# Sites are discovered by scanning the loaded image, never hardcoded, so a
# different dump cannot be silently mispatched. The one that must advance the
# counter is hal_clock_read, identified precisely by its `mfc0 rt,$9` being
# followed by `jr $ra`; the reads inside hal_clock_reset are followed by `ehb`
# and must NOT advance it, or that routine's catch-up loop never terminates.
CP0_COUNT_STEP = 0x1000
cp0_count = [0]
cp0_compare = [0]
GPR = [globals()['UC_MIPS_REG_%d' % i] for i in range(32)]


def _h_count_read(rt, advance):
    reg = GPR[rt]
    def hook(uc, addr, size, user):
        if advance:
            cp0_count[0] = (cp0_count[0] + CP0_COUNT_STEP) & 0xFFFFFFFF
        uc.reg_write(reg, cp0_count[0])
    return hook


def _h_compare_read(rt):
    reg = GPR[rt]
    def hook(uc, addr, size, user):
        uc.reg_write(reg, cp0_compare[0])
    return hook


def _h_count_write(rt):
    reg = GPR[rt]
    def hook(uc, addr, size, user):
        cp0_count[0] = uc.reg_read(reg) & 0xFFFFFFFF
    return hook


def _h_compare_write(rt):
    reg = GPR[rt]
    def hook(uc, addr, size, user):
        cp0_compare[0] = uc.reg_read(reg) & 0xFFFFFFFF
    return hook


def install_cp0_clock(uc, lo=0x80000180, hi=0x80200000):
    """Hook every CP0 Count/Compare access in the loaded image. Returns a count."""
    try:
        blob = bytes(uc.mem_read(v2p(lo), hi - lo))
    except UcError as e:
        print("[cp0] cannot scan for clock sites: %s" % e)
        return 0
    made = 0
    for off in range(0, len(blob) - 8, 4):
        w, nxt = struct.unpack_from('<II', blob, off)
        if (w & 0xFFE007F8) not in (0x40000000, 0x40800000):
            continue                      # not mfc0/mtc0 with sel 0
        rt, rd = (w >> 16) & 0x1f, (w >> 11) & 0x1f
        if rd not in (9, 11):
            continue                      # only Count and Compare
        va = lo + off
        if w & 0x00800000:                # mtc0 rt, rd
            h = _h_count_write(rt) if rd == 9 else _h_compare_write(rt)
        elif rd == 9:                     # mfc0 rt, Count
            h = _h_count_read(rt, advance=(nxt == I_JR_RA))
        else:                             # mfc0 rt, Compare
            h = _h_compare_read(rt)
        uc.hook_add(UC_HOOK_CODE, h, begin=va + 4, end=va + 7)
        made += 1
    return made

# Trampoline, classic MIPS32. Assembled by hand; each encoding is spelled out so
# it can be checked without an assembler.
IRQ_TRAMPOLINE = (
    0x3C1A9440,   # lui  $k0, 0x9440
    0x8F5A0100,   # lw   $k0, 0x100($k0)     ; EPC, ISA-mode bit included
    0x409A7000,   # mtc0 $k0, $14            ; EPC
    0x000000C0,   # ehb
    0x401A6000,   # mfc0 $k0, $12            ; Status
    0x375A0002,   # ori  $k0, $k0, 2         ; set EXL
    0x409A6000,   # mtc0 $k0, $12
    0x3C1B8000,   # lui  $k1, 0x8000
    0x377B0180,   # ori  $k1, $k1, 0x180
    0x03600008,   # jr   $k1                 ; -> 0x80000180, the real vector
    0x00000000,   # nop
)


def arm_irq(uc):
    """Install the trampoline and redirect the vector's Cause read.

    Every address here is specific to this image, so the original instruction is
    checked first and arming is refused on a mismatch rather than silently
    corrupting a different build.
    """
    got = _safe_rd32(uc, ECOS_VSR_CAUSE)
    if got != I_MFC0_V0_CAUSE:
        print("[irq] not arming: expected mfc0 $v0,$13 (0x%08X) at 0x%08X, found 0x%s"
              % (I_MFC0_V0_CAUSE, ECOS_VSR_CAUSE,
                 "%08X" % got if got is not None else "??"))
        return False
    uc.mem_map(IRQ_PHYS, 0x1000)
    uc.mem_write(IRQ_PHYS, struct.pack('<%dI' % len(IRQ_TRAMPOLINE), *IRQ_TRAMPOLINE))
    uc.mem_write(v2p(IRQ_CAUSE_SLOT), struct.pack('<I', IRQ_CAUSE_IP7))
    uc.mem_write(v2p(ECOS_VSR_CAUSE), struct.pack('<II',
                 0x3C029440,        # lui $v0, 0x9440
                 0x8C420104))       # lw  $v0, 0x104($v0)
    uc.ctl_flush_tb()               # mem_write alone does NOT invalidate TBs
    n = install_cp0_clock(uc)
    print("[irq] armed: trampoline at 0x%08X, vector Cause read redirected, "
          "%d CP0 clock site(s) shimmed" % (IRQ_VA, n))
    return True


def maybe_inject_tick(uc, pc, at_wait=True):
    """Redirect execution into the trampoline, if it is safe to do so.

    Two triggers. At a `wait` halt everything is exact: `wait` is never in a
    branch delay slot, so the interrupted PC is unambiguous. But the drivers
    busy-wait rather than idling -- the TSP reset loop at 0x801776F0 spins in a
    calibrated delay and never sleeps again -- so ticking only there starves
    anything with a timeout. Hence the second trigger at ordinary slice
    boundaries, which is fenced much more tightly:

      * never inside the vector's own code, where re-entry would corrupt the
        context it has half-saved;
      * never while the CPU is in 16-bit mode, because the branch-delay check
        below only understands 32-bit encodings;
      * never immediately after a branch or jump, because the PC would then be
        a delay slot and EPC would have to point at the branch instead.

    irq_inflight is not optional either -- the vector clears Status.EXL before
    calling the ISR, so EXL alone cannot say whether a tick is still in flight.
    """
    if not IRQ[0] or irq_inflight[0]:
        return pc
    st = uc.reg_read(UC_MIPS_REG_CP0_STATUS)
    if not (st & 1) or (st & 6):        # IE clear, or EXL/ERL already set
        return pc
    if not at_wait:
        if ECOS_VSR_LO <= pc <= ECOS_VSR_HI or isa16[0]:
            return pc
        if _is_branch(_safe_rd32(uc, pc - 4)):
            return pc
    uc.mem_write(v2p(IRQ_EPC_SLOT), struct.pack('<I', pc))   # refresh every tick
    irq_inflight[0] = True
    irq_age[0] = 0
    irq_count[0] += 1
    return IRQ_VA

def isa_probe(uc, addr, size, user):
    """Block hook: keep isa16[0] tracking the mode the CPU is really in."""
    if (addr & 2) or (size & 3):
        isa16[0] = True
    elif size >= 8:
        isa16[0] = False

def resume_pc(uc):
    """PC to restart emu_start() with, ISA-mode bit restored."""
    pc = uc.reg_read(UC_MIPS_REG_PC)
    # Unicorn halts the CPU on `wait` and emu_start() returns with PC pointing
    # just past it. WAIT exists only in the 32-bit ISA, so this resume is
    # certainly MIPS32 -- decide it exactly instead of leaning on the
    # block-shape flag, which happens to be right here only because the block
    # before the 4-byte `wait` block is 8 bytes long.
    if _safe_rd32(uc, pc - 4) == I_WAIT:
        idle_halt[0] += 1
        wait_halt[0] = True
        isa16[0] = False
        return pc
    if pc & 2:                                   # 2-mod-4: certainly 16-bit
        return pc | 1
    if isa16[0] and ISA16_LO <= pc <= ISA16_HI:
        return pc | 1
    return pc

def rd32(uc, va):
    return struct.unpack('<I', bytes(uc.mem_read(v2p(va), 4)))[0]

def step_trace(uc, n=400):
    """Single-step n instructions, return the PCs visited."""
    seq, pc = [], uc.reg_read(UC_MIPS_REG_PC)
    for _ in range(n):
        try: uc.emu_start(pc, 0xFFFFFFF0, timeout=0, count=1)
        except UcError: pass
        pc = uc.reg_read(UC_MIPS_REG_PC)
        seq.append(pc)
    return seq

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
            v = float(args[i])
        except ValueError:
            i += 1
            continue
        # Reject inf/nan/<=0: "inf" and "nan" parse happily, and a six-hex-digit
        # value such as 5E4016 overflows to inf, which would leave the run
        # loop's budget guard permanently false and the run never ending.
        if v > 0 and v == v and v != float('inf'):
            budget = v
            break
        print("[budget] ignoring %r: the wall-clock budget must be a finite "
              "positive number" % args[i])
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
    # ISA-mode tracking for resume_pc(). Range-limited to the application, which
    # is the only mixed-ISA image here; the measured cost is under 2% of a boot.
    uc.hook_add(UC_HOOK_BLOCK, isa_probe, begin=0x80000000, end=0x80FFFFFF)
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
            ki = sys.argv.index('-keyat') + 1
            if ki < len(sys.argv):
                riu.key_trigger = sys.argv[ki].encode()
            else:
                print("[input] -keyat needs a trigger string; keeping %r"
                      % riu.key_trigger.decode())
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
        # Park a return sequence at address 0 rather than trying to catch the
        # call in a hook: hooking is too late, because the fault happens inside
        # Unicorn while it translates the null page.
        #
        # CAVEAT, and the reason this is only a diagnostic: the stub does NOT
        # survive. eCos copies its exception vectors down to physical 0 during
        # startup, so by the time the application runs, 0/4/8 hold
        # `mfc0 $k0,$13 / nop / andi $k0,$k0,0x7f` and not this stub. An earlier
        # comment here claimed physical 0..0x17F "overwrites nothing" because it
        # sits below the application's load address of 0x80000180; that is wrong
        # -- the vectors are written there at run time, not loaded there.
        uc.mem_write(0, struct.pack('<III',
                                    0x24020000 | NULLRET[0],   # li $v0, N
                                    I_JR_RA,                   # jr $ra
                                    I_NOP))                    # (delay slot)
        uc.ctl_flush_tb()
        print("[null] calls through NULL pointers will return %d and continue"
              % NULLRET[0])

    # -irq : synthesise the eCos system tick (see arm_irq above). Off by
    # default, so the committed baseline capture is untouched. Arming is
    # deferred to the first idle halt: the exception vector to be patched only
    # exists once MBoot has decompressed the application into DRAM, and trying
    # at startup just reads zeroes.
    if '-irq' in sys.argv:
        IRQ_WANT[0] = True
        print("[irq] requested; will arm at the first idle halt")

    uc.reg_write(UC_MIPS_REG_SP, 0x8FF00000)
    uc.mem_write(0x14000c80, struct.pack('<II', I_JR_RA, I_NOP))   # usec delay -> ret



    print("=== MStar MST297B firmware re-hosted under Unicorn (MIPS32 LE) ===")
    print("=== UART TX tap: phys 0x%08x   wall budget: %.0fs ===" % (UART_THR, budget))
    print("--- serial output " + "-" * 52)

    pc, t0 = START_VA, time.time()
    nmapped = repairs = 0
    reason = "?"
    hist = collections.deque(maxlen=5)

    while True:
        if time.time() - t0 > budget:
            reason = "wall-clock budget exhausted"; break

        pending_fault[0] = None
        try:
            uc.emu_start(pc, 0xFFFFFFF0, timeout=0, count=slice_count[0])
            pc = resume_pc(uc)
        except OSError as e:
            reason = "native crash inside Unicorn: %s" % e
            break
        except UcError as e:
            pc = resume_pc(uc)
            if pending_fault[0] is not None:
                _acc, addr = pending_fault[0]
                if automap(uc, addr):
                    nmapped += 1; continue
                reason = "cannot map 0x%08x (pc=0x%08x): %s" % (addr, pc, e); break
            # hook never fired -> count-expiry artifact, treat as slice boundary

        # A `wait` halt: the guest asked to sleep until an interrupt. Under
        # -irq that is exactly where a tick is delivered. The slice ended in
        # microseconds, so it must not count towards the no-progress window --
        # five of them would pass instantly and trip the wedge detector.
        if wait_halt[0]:
            wait_halt[0] = False
            if IRQ_WANT[0]:
                IRQ_WANT[0] = False          # one attempt, then report and move on
                IRQ[0] = arm_irq(uc)
                if IRQ[0]:
                    uc.hook_add(UC_HOOK_CODE, _irq_done,
                                begin=ECOS_ERET, end=ECOS_ERET + 3)
                    slice_count[0] = SLICE_IRQ
            if IRQ[0]:
                pc = maybe_inject_tick(uc, pc, at_wait=True)
                hist.clear()
                continue

        # Ordinary slice boundary: the second tick trigger, plus the watchdog
        # that stops a context switch inside the ISR from wedging the latch.
        if IRQ[0]:
            if irq_inflight[0]:
                irq_age[0] += 1
                if irq_age[0] > IRQ_INFLIGHT_MAX:
                    irq_inflight[0] = False
                    irq_age[0] = 0
                    irq_dropped[0] += 1
            pc = maybe_inject_tick(uc, pc, at_wait=False)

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
            if idle_halt[0]:
                reason = ("eCos is idle: the CPU halted on the `wait` at "
                          "0x800A5658 %d time(s). Driver bring-up finished and "
                          "every thread is blocked on a timed alarm, so only "
                          "Cyg_Thread::idle_thread_main is runnable. Nothing "
                          "will happen without a timer interrupt."
                          % idle_halt[0])
                print("\n[idle] eCos idle thread reached; the boot needs a "
                      "system tick to go further")
                break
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
    print("pc=0x%08x  elapsed=%.1fs  pages mapped=%d  repairs=%d"
          % (uc.reg_read(UC_MIPS_REG_PC), el, nmapped, repairs))
    if IRQ[0] or idle_halt[0]:
        print("idle `wait` halts=%d   ticks injected=%d   in-flight ticks "
              "abandoned=%d" % (idle_halt[0], irq_count[0], irq_dropped[0]))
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
