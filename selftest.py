#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Self-test -- boot every flash image and check the UART log in four ways.

Runs the emulator exactly the way run_normal.py does (autoboot left alone, no
console input), then checks the captured UART output. Any failure exits
non-zero, so this doubles as the regression check after touching the emulator.

Four kinds of check, because presence alone is not enough:

  REQUIRED         strings that must appear. ONLY strings that mean SUCCESS --
                   see the warning below.
  FORBIDDEN        strings that must NOT appear. Each is the failure twin of
                   something that already works, so its return means a landed
                   fix regressed. Presence-only tests cannot catch a regression
                   that *adds* output, which is exactly what un-fixing a bug
                   does.
  ORDERED          a curated spine of stage transitions whose first occurrences
                   must appear in the declared order.
  STOP REASON      how the run ended. The emulator crashing is never acceptable
                   however much log was produced first.

Plus a byte-count floor (a coarse tripwire, never an equality) and a ledger of
the failures that are still present, described under KNOWN_REMAINING below.

WARNING -- only assert strings that mean SUCCESS
------------------------------------------------
This has bitten twice. "MDrv_SYS_GetChipID" is printed ONLY when the chip-ID
check fails, and "MDrv_PNL_Init" ONLY when the environment read fails and the
app falls back to defaults. Both looked like progress markers, both were added
as milestones, and fixing the underlying bugs made them vanish -- so the test
would have failed *because the emulator got better*. Before adding a string,
find it in the firmware and check which branch prints it. If it reports an
error, a fallback, a retry or a default being used, it belongs in FORBIDDEN or
KNOWN_REMAINING, never in REQUIRED.

Note also that the byte count is a regression tripwire, not a progress metric:
fixing a bug usually makes the log SHORTER, because verbose error messages stop
being printed. The log went 5304 -> 8566 -> 5886 bytes across three consecutive
fixes, each step more correct than the last.

Several flash dumps are handled in one pass: every *.bin in this folder is
booted in turn through the emulator's -img flag. Expected strings come from
whichever of these matches first:

  1. <image-stem>.expect   -- a text file next to the .bin: one required
                              string per line under a [normal] / [hitkey]
                              header, lines starting with '#' ignored
  2. EXPECT[<image file name>] below
  3. GENERIC -- the MStar/MBoot markers, right for any MST297B dump

    python selftest.py                     every *.bin, normal boot
    python selftest.py 120                 shorter wall-clock budget per run
    python selftest.py --img other.bin     just that image (repeatable)
    python selftest.py --hitkey            also do the Enter-at-autoboot run
    python selftest.py 300 --irq           also do the synthetic-tick run
    python selftest.py --list              show the plan, run nothing
"""
import ast
import glob
import io
import os
import sys

from demo_common import (HERE, VALUE_FLAGS, first_difference, passthrough_args,
                         run, seconds_from_argv)

# ---------------------------------------------------------------------------
# What a good boot looks like.
#
# Strings are matched literally against the raw UART capture, so keep them free
# of ANSI colour escapes (the firmware wraps many lines in ESC[1;37m ... ESC[0m
# -- assert only the plain-text part) and of any value the firmware formats in,
# such as an address, a size or a counter.
# ---------------------------------------------------------------------------

# Shared IPL/MBoot spine. The normal and hitkey captures are byte-identical for
# their first ~1300 bytes, so these are declared once and used by both.
COMMON_BOOT = [
    "BOOTSPI",                                # IPL alive, booting from SPI
    "BIST0_OK",                               # MIU0 memory BIST passed
    "_OK!decomp",                             # IPL check OK, decompression starting
    "[AT][MB][start ub]",                     # IPL handing control to MBoot
    "U-Boot 2011.06",                         # bootloader banner
    "Hello U-Boot",                           # MstarInit() good path
    "Stack Pointer at:",                      # post-relocation SP report
    "mem initial, start",                     # heap window set up
    "Now running in RAM - U-Boot at",         # relocation into DRAM done
    "In:    serial",                          # stdin bound
    "Out:   serial",                          # stdout bound
    "Err:   serial",                          # stderr bound
    " set bootargs ",                         # bootargs stage (padding-proof form)
    "@@@[main_loop]",                         # board init complete, main_loop reached
    "Hit any key to stop autoboot",           # autoboot prompt shown
]

# Baseline run: no key pressed, the board autoboots all the way into eCos.
GENERIC_NORMAL = COMMON_BOOT + [
    "Check USB port[",                        # MBoot USB probe entered
    "[USB] USB EHCI LIB VER",                 # EHCI library linked in
    "[USB] Port 0 is Enabled",                # port enable succeeded
    "[USB] TV_usb_init--",                    # UTMI/PHY init returned
    "LZMA Decompression...CRC check success",  # app image unpacked and CRC-verified
    "## Starting application at",             # control handed to eCos
    "Register_netisr",                        # BSD netisr registered
    "[eCos][CPU INFO]",                       # eCos HAL up
    "[eCos] UtopiaInit",                      # MStar driver framework starting
    "Flash is detected (",                    # app's SPI probe hit a real JEDEC entry
    "Auth OK",                                # chip identity accepted
    "<FWTSP> : RASP from",                    # TSP bound a source (source name cut:
                                              #   four alternatives sit in the image)
    "Mstar USB initial,",                     # app-side USB stack up
    "[NCM] The allocted address is",          # non-cached alloc succeeded
    "Init Software Timer ok",                 # MsOS software timers up
    "usbcore: regtered new driver hub",       # hub driver registered ("regtered" is
                                              #   the firmware's own typo)
    "usbcore: regtered new driver usb-storage",
    "[USB] MS USB Host Lib for",              # host library bound to the chip variant
    "Init chip K5AP",                         # USB host controller init
    "[USB] constant upll NLib",               # deepest line reached today
]

# Key run: Enter at the autoboot prompt, then printenv at the shell. Never
# reaches eCos, so no eCos strings here.
GENERIC_HITKEY = COMMON_BOOT + [
    "k5ap# printenv",                         # prompt AND the echo of the injected
                                              #   command: proves the RX path worked
    "bootcmd=",                               # printenv produced output
    "Environment size:",                      # ...and ran to completion
]

# -irq run: the synthetic eCos system tick is armed, so the boot continues past
# the idle loop. The capture is a strict byte-for-byte EXTENSION of the normal
# one, so the whole normal list applies unchanged.
#
# Only ONE string may be added. The tick gains exactly four distinct lines and
# three of them -- "can't reset", "port 0 hcd not allocated!!!" and "Reset TSP
# CPU fail" -- are error-branch prints whose success twins are still in the
# image. Requiring those would be the MDrv_SYS_GetChipID trap for a third time;
# they go in KNOWN_REMAINING instead. "[FUNC MApi_DB_DFT_GetPCHIntf_CT]" is an
# unconditional entry trace in a function with no branch in it, so it is the one
# line in the tail that says "execution got here" rather than "something failed".
GENERIC_IRQ = GENERIC_NORMAL + [
    "[FUNC MApi_DB_DFT_GetPCHIntf_CT]",       # reached the DB/DFT path past idle
]

GENERIC = {"normal": GENERIC_NORMAL, "hitkey": GENERIC_HITKEY, "irq": GENERIC_IRQ}

# ---------------------------------------------------------------------------
# Strings that must NEVER appear. Each marks a bug that has already been fixed;
# its return means a regression. Never add one without first confirming it is
# absent from the current logs -- validate_strings() below does that check.
# ---------------------------------------------------------------------------
FORBIDDEN_COMMON = [                          # IPL / MBoot phase, every scenario
    "BIST0_FAIL",                             # BIST failure branch: IPL parks forever
    "AppMagicFlag ERROR !!",                  # app magic not found -- the -noflash
                                              #   signature; guards the ISP READ fix
    "using default environment",              # env CRC rejected, defaults used --
                                              #   makes every printenv assertion mean
                                              #   something
    "ERROR: Environment import failed",
    "No input devices available!",            # console bind failed
    "Please RESET the board",                 # MstarInit() hard-failure path
]

FORBIDDEN_NORMAL = FORBIDDEN_COMMON + [
    "CRC check error",                        # twin of "CRC check success"
    # --- the already-landed application-phase fixes ---
    "MDrv_SYS_GetChipID",                     # printed ONLY when the chip-ID check
                                              #   fails; silenced by 0x1F003C00 -> 0xD0
    "Wrong Chip ID",
    "Auth NG",                                # twin of the required "Auth OK"
    "MDrv_PNL_Init",                          # printed ONLY when the env read fails
    "Unknown flash type",                     # JEDEC table miss -> default type
    "detect flash type",                      # fallback-only print that READS like
                                              #   progress: the same trap shape
    "Read Env First Block Error",             # guards the ISP sequential-READ fix
    "Read mirror block Fail",
    "Env Not init",
    "Read Flash Data Failed",
    "shmem name creating failed.",            # the 61 lookup misses each fall through
                                              #   to a create that currently succeeds
    "re-registered netisr",                   # twin of "Register_netisr"
    "does not not support port",              # twin of "Init chip K5AP" (the doubled
                                              #   "not" is the firmware's)
]

FORBIDDEN_HITKEY = FORBIDDEN_COMMON + [
    "Unknown command 'printenv'",             # -cmd injection or cmd_tbl_t regressed
]

FORBIDDEN = {"normal": FORBIDDEN_NORMAL, "hitkey": FORBIDDEN_HITKEY,
             "irq": FORBIDDEN_NORMAL}

# ---------------------------------------------------------------------------
# Failures that are STILL PRESENT. Neither required nor forbidden -- reported
# only. When one disappears the harness says so, and the fix should be locked in
# by moving that string into FORBIDDEN above. That promotion step is the point:
# it turns "which strings are safe to assert" from a one-off judgement call into
# a maintained ledger.
#
# The counts are for reporting. Never assert a count: they move with unrelated
# work.
# ---------------------------------------------------------------------------
KNOWN_REMAINING_COMMON = [
    ("This function doesn't support", 1),     # do_spi_init_partition is a stub
    ("Unknown command 'panel_pre_init'", 1),  # in the image but not registered
    ("len is zero", 1),                       # raw_read called with length 0
    ("LogoInMboot2Dram Fail!!", 1),           # consequence of the above
    ("MsDrv_JpdStartDecode: Init failed", 1),  # consequence
    ("MsDrv_SetStatus:E_JPEG_DECODE_ERR", 1),  # consequence
]

KNOWN_REMAINING_NORMAL = KNOWN_REMAINING_COMMON + [
    ("[USB] No USB is connecting", 1),        # no USB device is modelled
    ("[USB] USB init failed", 1),
    ("Error, couldn't init Lowlevel part", 1),
    ("FAIL : can not init usb!!", 1),
    ("USB is stopped. Please issue 'usb start' first.", 1),
    ("MsOS_CPU_DisableInterrupt is not supported", 5),   # unimplemented primitive
    ("MsOS_CPU_RestoreInterrupt is not supported", 5),
    ("shmem name not found.", 61),            # Utopia lookup miss, then a good create
    ("Not support AESDMA", 1),                # AES DMA block not modelled
    ("<Bad format string:", 3),               # firmware printf cannot read a format
                                              #   pointer
    ("Wrong Dolby Version", 1),               # auth sub-check still fails
]

# The -irq tail. All three are failures, which is precisely why they are here
# and not in the required list. The "Reset TSP CPU fail" count is wall-clock
# dependent (126 to 1130 observed) because the driver retries until the budget
# runs out, so its expected count is nominal and only "gone" is meaningful.
KNOWN_REMAINING_IRQ = KNOWN_REMAINING_NORMAL + [
    ("can't reset", 1),                       # USB host controller reset failed
    ("port 0 hcd not allocated!!!", 1),       # ...so no host controller exists
    ("Reset TSP CPU fail", 1),                # TSP block is not modelled; retries
]

KNOWN_REMAINING = {"normal": KNOWN_REMAINING_NORMAL,
                   "hitkey": KNOWN_REMAINING_COMMON,
                   "irq": KNOWN_REMAINING_IRQ}

# ---------------------------------------------------------------------------
# Stage transitions whose first occurrences must appear in this order. A curated
# spine, NOT the whole REQUIRED list: several required strings sit in an order
# that is an init-order accident and could legitimately flip (Register_netisr vs
# [eCos][CPU INFO] are 38 bytes apart; the three usbcore/quirk lines interleave).
# ---------------------------------------------------------------------------
ORDERED_NORMAL = [
    "BOOTSPI",
    "BIST0_OK",
    "[AT][MB][start ub]",
    "U-Boot 2011.06",
    "Now running in RAM - U-Boot at",
    "In:    serial",
    "@@@[main_loop]",
    "Hit any key to stop autoboot",
    "LZMA Decompression...CRC check success",
    "## Starting application at",
    "[eCos][CPU INFO]",
    "[eCos] UtopiaInit",
    "Flash is detected (",
    "Auth OK",
    "Init chip K5AP",
]

ORDERED_HITKEY = [
    "BOOTSPI",
    "BIST0_OK",
    "[AT][MB][start ub]",
    "U-Boot 2011.06",
    "Now running in RAM - U-Boot at",
    "In:    serial",
    "@@@[main_loop]",
    "Hit any key to stop autoboot",
    "k5ap# printenv",
    "bootcmd=",
    "Environment size:",
]

ORDERED_IRQ = ORDERED_NORMAL + [
    "[FUNC MApi_DB_DFT_GetPCHIntf_CT]",       # strictly after everything above
]

ORDERED = {"normal": ORDERED_NORMAL, "hitkey": ORDERED_HITKEY, "irq": ORDERED_IRQ}

# ---------------------------------------------------------------------------
# How the run ended. demo_common.run() strips the "stop: " prefix.
# ---------------------------------------------------------------------------
# The emulator failing is never acceptable, however much log came first.
FATAL_STOPS = (
    "native crash inside Unicorn",
    "fault inside timer page",
    "cannot map 0x",
    "(not reported)",                         # died without printing a stop line
)

# Guest-level stops that are fine, matched as a prefix. Widen deliberately.
ALLOWED_STOPS = {
    "normal": (
        "eCos is idle",                             # today's stop: the tick is missing
        "jumped through a NULL function pointer",
        "execution reached low memory at",          # -nullret variant
        "wedged at pc=",
        "calls through NULL function pointers absorbed",
    ),
    "hitkey": (
        "wedged at pc=",                            # today: idle at the shell prompt
        "wall-clock budget exhausted",              # also idle, just noticed later
    ),
    "irq": (
        # A healthy -irq run never terminates by itself: the TSP driver retries
        # its reset until the budget runs out. For every other scenario that
        # would mean truncation, which is why this is per-scenario.
        "wall-clock budget exhausted",
    ),
}

# Stop reasons that FAIL a given scenario. This is what actually proves -irq
# worked: without a tick the boot parks in the eCos idle loop, so seeing that
# stop reason under -irq means the tick never fired. It has the right polarity --
# it cannot be satisfied by the boot merely failing somewhere else.
FORBIDDEN_STOPS = {
    "irq": ("eCos is idle",),
}

# Coarse tripwire only -- a floor, never an equality, because a correctness fix
# usually makes the log shorter. Measured: stripping every currently-known
# failure line would leave ~2422 (normal) / ~2293 (hitkey) bytes, and these sit
# ~18% below that. A -noflash dead-end produces 1928 and trips the floor.
MIN_BYTES = {"normal": 2000, "hitkey": 1800, "irq": 5950}

# Informational only. The emulator is fully deterministic -- four runs of the
# same command produce byte-identical logs -- so drift means something really
# changed. A byte-exact golden log is deliberately NOT used: it cannot tell a
# fix from a regression, and it would freeze in every KNOWN_REMAINING failure.
BASELINE_BYTES = {"normal": 5886, "hitkey": 2793}
WARN_DRIFT = 0.10

# Per-image overrides. Add an entry when a dump prints something different
# (another board name, another U-Boot build) -- or drop a <stem>.expect file
# next to the .bin instead, which takes priority and needs no code change.
#
# Strings true of THIS dump only, kept out of GENERIC so another MST297B image
# with a different MBoot build or environment still passes.
MANTA_NORMAL = GENERIC_NORMAL + [
    "MBOT-1106.0.10.936a0fd.201806111716",    # exact MStar build id
    "offset 0x32000, size 0x400",             # app header read out of flash
    "offset 0x3201C, size 0x2A6BDE",          # the LZMA payload read
    "Flash is detected (0x0D00, 0x5E, 0x40, 0x16)",   # the board's real Zbit part
]

MANTA_HITKEY = GENERIC_HITKEY + [
    "MBOT-1106.0.10.936a0fd.201806111716",
    "offset 0xB000, size 0x400",              # boot-info block read
    # Environment variables that exist ONLY in the flash env block, not in
    # MBoot's compiled-in default environment. Asserting a default-env variable
    # (console=, vram=, osd_language=) would pass even if the flash env read had
    # failed -- the MDrv_PNL_Init trap in a new costume.
    "AP_SW_MODEL=0x0001",
    "CUSTOMER_OUI=0x169B",
    "UARTOnOff=on",
    "bootargs=BOOTLOGO_IN_MBOOT",
    "bootcmd=usb exit;spi_rdc 0x80B00000",    # the default is "if mmc rescan..."
    "info_exchange=spi",
]

# The -irq run is the normal run plus the one safe post-idle marker; every
# image-specific string from the normal list still applies, because the capture
# is a strict extension of it.
MANTA_IRQ = MANTA_NORMAL + [
    "[FUNC MApi_DB_DFT_GetPCHIntf_CT]",       # reached the DB/DFT path past idle
]

EXPECT = {
    "Manta_DVBT2_DVBT018.bin": {"normal": MANTA_NORMAL, "hitkey": MANTA_HITKEY,
                                "irq": MANTA_IRQ},
}

SCENARIOS = {
    # scenario  emulator flags -- "normal" adds nothing, as run_normal.py does
    "normal": [],
    "hitkey": ["-hitkey", "-key", "0x0d", "-cmd", "printenv"],
    "irq": ["-irq"],
}

# -irq needs to reach roughly 1.01x the point a default boot reaches, because
# the new output starts immediately after the old frontier. Below this the run
# is simply truncated and fails on the missing required string, which is a clean
# but unhelpful failure -- so warn instead of letting it look like a regression.
IRQ_MIN_SECONDS = 300


def parse_expect_file(path):
    """Read a <stem>.expect file into {scenario: [strings]}.

    One required string per line, taken literally including any trailing
    spaces-free '#' (the U-Boot prompt is "k5ap#"), so only a line *starting*
    with '#' is a comment. A [normal] or [hitkey] header says which run the
    strings below it apply to; lines before any header belong to [normal].
    """
    out = {"normal": [], "hitkey": []}
    section = "normal"
    with open(path, "r") as fh:
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("[") and line.endswith("]"):
                section = line[1:-1].strip().lower()
                out.setdefault(section, [])
                continue
            out[section].append(line)
    return out


def expectations_for(image):
    """Required strings for one image, and where they came from."""
    side_car = os.path.splitext(image)[0] + ".expect"
    if os.path.exists(side_car):
        return parse_expect_file(side_car), os.path.basename(side_car)
    name = os.path.basename(image)
    if name in EXPECT:
        return EXPECT[name], "EXPECT[%r]" % name
    return GENERIC, "generic MST297B markers"


def applicable(strings, extra):
    """Drop expectations that the emulator flags in use make untrue.

    -flashid changes which JEDEC id the firmware sees, so the exact
    "Flash is detected (0x0D00, ...)" line no longer holds; the truncated
    "Flash is detected (" in GENERIC still does.
    """
    if "-flashid" in extra:
        strings = [s for s in strings if not s.startswith("Flash is detected (0x")]
    if "-noflash" in extra:
        return []           # a deliberate dead-end run proves nothing about depth
    return strings


def images_from_argv():
    """Images named with --img, else every *.bin sitting next to this script."""
    picks = [sys.argv[i + 1] for i, a in enumerate(sys.argv)
             if a == "--img" and i + 1 < len(sys.argv)]
    if picks:
        return [p if os.path.isabs(p) else os.path.join(HERE, p) for p in picks]
    return sorted(glob.glob(os.path.join(HERE, "*.bin")))


def check(log, wanted):
    """[(string, found?)] for every required string, in the declared order."""
    return [(s, s.encode("latin-1") in log) for s in wanted]


def check_forbidden(log, banned):
    """Forbidden strings that are present -- each one is a regression."""
    return [s for s in banned if s.encode("latin-1") in log]


def check_order(log, spine):
    """Out-of-order pairs among the spine's first occurrences.

    Strings that are absent are skipped: their absence is already a REQUIRED
    failure, and reporting it twice only obscures the ordering result.
    """
    seen = []
    for s in spine:
        at = log.find(s.encode("latin-1"))
        if at >= 0:
            seen.append((at, s))
    bad = []
    for (a_at, a), (b_at, b) in zip(seen, seen[1:]):
        if b_at < a_at:
            bad.append((a, b, a_at, b_at))
    return bad


def check_stop(stop, scenario):
    """(fatal?, recognised?) for the run's stop reason."""
    for f in FATAL_STOPS + FORBIDDEN_STOPS.get(scenario, ()):
        if f in stop:
            return True, True
    for ok in ALLOWED_STOPS.get(scenario, ()):
        if stop.startswith(ok) or ok in stop:
            return False, True
    return False, False


def ledger(log, scenario):
    """Known-remaining failures: (string, expected, actual) for each."""
    out = []
    for s, expected in KNOWN_REMAINING.get(scenario, []):
        out.append((s, expected, log.count(s.encode("latin-1"))))
    return out


def report(image, scenario, wanted, source, log, stop, log_name, injected):
    """Print one run's verdict; return a list of failure descriptions."""
    results = check(log, wanted)
    missing = [s for s, ok in results if not ok]
    present = check_forbidden(log, FORBIDDEN.get(scenario, []))
    disorder = check_order(log, ORDERED.get(scenario, []))
    fatal, recognised = check_stop(stop, scenario)
    floor = MIN_BYTES.get(scenario, 0)

    print("=" * 70)
    print("SELF-TEST  %s  --  %s run" % (os.path.basename(image), scenario))
    print("=" * 70)
    for line in injected:
        print("  %s" % line)
    print("  UART bytes captured : %d" % len(log))
    print("  saved to            : %s" % log_name)
    print("  run ended with      : %s" % stop)
    print("  expectations from   : %s" % source)

    print("  required strings (%d):" % len(results))
    for s, ok in results:
        print("     [%s] %s%s" % ("x" if ok else " ", s, "" if ok else "   <-- MISSING"))

    banned = FORBIDDEN.get(scenario, [])
    print("  forbidden strings (%d): %s"
          % (len(banned), "none present"
             if not present else "%d PRESENT" % len(present)))
    for s in present:
        print("     [!] %s   <-- REGRESSION, this was fixed" % s)

    spine = ORDERED.get(scenario, [])
    print("  ordering (%d stages): %s"
          % (len(spine), "in order" if not disorder else "%d OUT OF ORDER" % len(disorder)))
    for a, b, a_at, b_at in disorder:
        print("     [!] %r (@%d) appears after %r (@%d)" % (a, a_at, b, b_at))

    failures = []
    if missing:
        failures.append("%d required string(s) missing" % len(missing))
    if present:
        failures.append("%d forbidden string(s) present" % len(present))
    if disorder:
        failures.append("%d stage(s) out of order" % len(disorder))
    if fatal:
        failures.append("unacceptable stop reason")
        if any(f in stop for f in FORBIDDEN_STOPS.get(scenario, ())):
            print("     [!] this stop reason is not allowed for the %r scenario"
                  % scenario)
        else:
            print("     [!] FATAL: the emulator itself failed, not the guest")
    elif not recognised:
        print("     [?] unrecognised stop reason -- not a failure, but check it "
              "and add it to ALLOWED_STOPS[%r] if it is expected" % scenario)
    if len(log) < floor:
        failures.append("only %d UART bytes, floor is %d" % (len(log), floor))
        print("     [!] UART capture below the %d-byte floor" % floor)

    base = BASELINE_BYTES.get(scenario)
    if base and abs(len(log) - base) > base * WARN_DRIFT:
        print("     [i] byte count %d differs from the %d baseline by more than "
              "%.0f%% -- not a failure (a fix often shortens the log), but worth "
              "a look" % (len(log), base, WARN_DRIFT * 100))

    rows = ledger(log, scenario)
    if rows:
        gone = [(s, e) for s, e, a in rows if a == 0]
        print("  known-remaining failures (%d tracked, reported only):" % len(rows))
        for s, expected, actual in rows:
            note = ""
            if actual == 0:
                note = "   <-- GONE"
            elif actual != expected:
                note = "   (was %d)" % expected
            print("     [%s] x%-3d %s%s" % (" " if actual == 0 else "x", actual, s, note))
        for s, _ in gone:
            print("     NOTE: %r is no longer in the log. A bug appears to have" % s)
            print("           been fixed. Confirm, then MOVE it from KNOWN_REMAINING")
            print("           into FORBIDDEN so it cannot come back.")

    print("  result: %s" % ("PASS" if not failures else
                            "FAIL (%s)" % "; ".join(failures)))
    print()
    return failures


def emulator_value_flags():
    """mst297b_emu.py's own VALUE_FLAGS, read without importing it.

    Importing the emulator has side effects -- it constructs Riu(), which opens
    (and truncates) serial.log -- so the tuple is lifted out of the source with
    ast instead of by import.
    """
    try:
        src = io.open(os.path.join(HERE, "mst297b_emu.py"), encoding="utf-8").read()
        tree = ast.parse(src)
    except (OSError, SyntaxError):
        return None
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name) and t.id == "VALUE_FLAGS":
                    try:
                        return tuple(ast.literal_eval(node.value))
                    except ValueError:
                        return None
    return None


def validate_strings():
    """Sanity-check the tables themselves before booting anything.

    A string that is both required and forbidden, or listed twice, is a
    bookkeeping mistake that would otherwise show up as a confusing run failure.
    """
    problems = []
    # The demo runner and the emulator each keep their own list of flags that
    # take a value. When they drift the value is dropped by one and then read as
    # the wall-clock budget by the other -- and "-flashid 5E4016" parses as
    # float('inf'), so the run never ends. Catch that here rather than in a
    # three-minute boot.
    emu_flags = emulator_value_flags()
    if emu_flags is None:
        problems.append("cannot read VALUE_FLAGS out of mst297b_emu.py")
    elif set(emu_flags) != set(VALUE_FLAGS):
        problems.append(
            "VALUE_FLAGS drift: emulator has %s, demo_common has %s"
            % (sorted(set(emu_flags) - set(VALUE_FLAGS)) or "nothing extra",
               sorted(set(VALUE_FLAGS) - set(emu_flags)) or "nothing extra"))
    for scenario in ("normal", "hitkey", "irq"):
        req = set(GENERIC.get(scenario, []))
        ban = set(FORBIDDEN.get(scenario, []))
        both = req & ban
        for s in sorted(both):
            problems.append("%s: %r is both required and forbidden" % (scenario, s))
        known = {s for s, _ in KNOWN_REMAINING.get(scenario, [])}
        for s in sorted(known & ban):
            problems.append("%s: %r is both known-remaining and forbidden" % (scenario, s))
        for s in sorted(known & req):
            problems.append("%s: %r is both known-remaining and required" % (scenario, s))
        for s in ORDERED.get(scenario, []):
            if s not in req:
                problems.append("%s: ordered stage %r is not in the required list"
                                % (scenario, s))
    return problems


def main():
    problems = validate_strings()
    if problems:
        print("ERROR: the expectation tables contradict themselves:")
        for p in problems:
            print("  %s" % p)
        return 2

    images = images_from_argv()
    if not images:
        print("ERROR: no flash images found (looked for *.bin in %s)" % HERE)
        return 2
    missing_files = [i for i in images if not os.path.exists(i)]
    if missing_files:
        for i in missing_files:
            print("ERROR: image not found: %s" % i)
        return 2

    scenarios = (["normal"]
                 + (["hitkey"] if "--hitkey" in sys.argv else [])
                 + (["irq"] if "--irq" in sys.argv else []))
    seconds = seconds_from_argv(240)   # per emulator run
    extra = passthrough_args()          # -cpu MODEL, -blk, -bootdelay N, ...

    print("Self-test plan: %d image(s) x %d scenario(s), %.0fs budget each"
          % (len(images), len(scenarios), seconds))
    for image in images:
        wanted, source = expectations_for(image)
        for scenario in scenarios:
            strings = applicable(wanted.get(scenario, []), extra)
            print("  %-32s %-7s %2d required, %2d forbidden, %2d ordered (%s)"
                  % (os.path.basename(image), scenario, len(strings),
                     len(FORBIDDEN.get(scenario, [])),
                     len(ORDERED.get(scenario, [])), source))
    print()
    if "--list" in sys.argv:
        return 0

    verdicts = []
    logs = {}
    for image in images:
        wanted, source = expectations_for(image)
        stem = os.path.splitext(os.path.basename(image))[0]
        for scenario in scenarios:
            strings = applicable(wanted.get(scenario, []), extra)
            log_name = "selftest_%s_%s.log" % (stem, scenario)
            args = ["-img", image] + SCENARIOS[scenario] + extra
            if scenario == "irq" and seconds < IRQ_MIN_SECONDS:
                print("  [i] --irq with only %.0fs: the new output starts just "
                      "after the point a default boot reaches, so anything under "
                      "%ds is likely to be cut off before it appears\n"
                      % (seconds, IRQ_MIN_SECONDS))
            log, stop, injected = run(args, log_name, seconds=seconds)
            logs[(image, scenario)] = log
            if not strings:
                print("  (no %s expectations for %s -- skipped)\n"
                      % (scenario, os.path.basename(image)))
                continue
            if scenario == "hitkey" and not any("inject" in ln for ln in injected):
                print("  [!] no keypress injection was reported -- the -hitkey "
                      "path did not arm\n")
                verdicts.append((os.path.basename(image), scenario,
                                 ["keypress injection did not fire"]))
                continue
            failures = report(image, scenario, strings, source,
                              log, stop, log_name, injected)
            verdicts.append((os.path.basename(image), scenario, failures))

        # Cross-scenario invariant: the two runs are the same boot until the key
        # is pressed, so they must be byte-identical at least up to the autoboot
        # prompt. Catches scenario-flag leakage and pre-prompt non-determinism
        # without pinning an exact offset.
        # -irq must produce a STRICT byte-for-byte EXTENSION of the normal
        # capture. That single check carries the scenario: it proves both that
        # arming the tick perturbed nothing before the idle point, and that the
        # boot then went further. It is self-calibrating, so unlike a byte count
        # or an md5 it cannot go stale when the emulator improves.
        n, q = logs.get((image, "normal")), logs.get((image, "irq"))
        if n and q:
            if not q.startswith(n):
                at = first_difference(n, q)
                print("  [!] the -irq capture is NOT an extension of the normal "
                      "one; they diverge at byte %s -- arming the tick changed "
                      "the boot before the idle point" % at)
                verdicts.append((os.path.basename(image), "irq-prefix",
                                 ["irq capture diverges from normal"]))
            elif len(q) <= len(n):
                print("  [!] the -irq capture is no longer than the normal one "
                      "(%d vs %d bytes): the tick did not advance the boot"
                      % (len(q), len(n)))
                verdicts.append((os.path.basename(image), "irq-prefix",
                                 ["irq capture did not extend normal"]))
            else:
                print("  cross-scenario: -irq extends the normal capture by %d "
                      "bytes (%d -> %d)" % (len(q) - len(n), len(n), len(q)))
            print()

        a, b = logs.get((image, "normal")), logs.get((image, "hitkey"))
        if a and b:
            at = first_difference(a, b)
            prompt = a.find(b"Hit any key to stop autoboot")
            print("  cross-scenario: normal and hitkey diverge at byte %s; the "
                  "autoboot prompt starts at %d" % (at, prompt))
            if at is not None and prompt >= 0 and at < prompt:
                print("     [!] they diverge BEFORE the prompt -- the scenario "
                      "flags are leaking into the shared boot path")
                verdicts.append((os.path.basename(image), "cross-scenario",
                                 ["captures diverge before the autoboot prompt"]))
            print()

    if not verdicts:
        print("ERROR: nothing was actually checked -- every scenario was skipped.")
        print("       (a flag such as -noflash disables the expectations, so the")
        print("        run would otherwise report success having asserted nothing)")
        return 2

    print("=" * 70)
    print("SUMMARY")
    print("=" * 70)
    failed = 0
    for name, scenario, failures in verdicts:
        if failures:
            failed += 1
            print("  FAIL  %-32s %-7s %s" % (name, scenario, "; ".join(failures)))
        else:
            print("  PASS  %-32s %-7s" % (name, scenario))
    print()
    if failed:
        print("SELF-TEST FAILED -- %d of %d run(s) had problems."
              % (failed, len(verdicts)))
        return 1
    print("SELF-TEST PASSED -- %d run(s), every check clean." % len(verdicts))
    return 0


if __name__ == "__main__":
    sys.exit(main())
