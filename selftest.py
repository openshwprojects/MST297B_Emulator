#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Self-test -- boot every flash image and require known strings in the log.

Runs the emulator exactly the way run_normal.py does (autoboot left alone, no
console input), then checks the captured UART output against a list of strings
that a healthy boot must produce. Any string missing means failure, and the
script exits non-zero, so it can be used as a regression check after touching
the emulator.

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
    python selftest.py --list              show the plan, run nothing
"""
import glob
import os
import sys

from demo_common import HERE, passthrough_args, run, seconds_from_argv

# ---------------------------------------------------------------------------
# What a good boot looks like.
#
# Strings are matched literally against the raw UART capture, so keep them
# short and free of anything the firmware might re-wrap or colour-escape.
# ---------------------------------------------------------------------------

# Baseline run: no key pressed, the board autoboots all the way into eCos.
GENERIC_NORMAL = [
    "BOOTSPI",                                # IPL alive, booting from SPI
    "BIST0_OK",                               # memory BIST passed
    "U-Boot 2011.06",                         # bootloader banner
    "Now running in RAM - U-Boot at",         # relocation done
    "Hit any key to stop autoboot",           # autoboot prompt reached
    "LZMA Decompression...CRC check success",  # kernel image unpacked and valid
    "Starting application at",                # control handed to the app
    "[eCos][CPU INFO]",                       # eCos running
    "UtopiaInit",                             # MStar driver layer initialised
]

# Key run: Enter at the autoboot prompt, then printenv at the shell.
GENERIC_HITKEY = [
    "Hit any key to stop autoboot",
    "k5ap#",                                  # U-Boot command prompt reached
    "bootcmd=",                               # printenv produced output
    "Environment size:",                      # ...and finished it
]

GENERIC = {"normal": GENERIC_NORMAL, "hitkey": GENERIC_HITKEY}

# Per-image overrides. Add an entry when a dump prints something different
# (another board name, another U-Boot build) -- or drop a <stem>.expect file
# next to the .bin instead, which takes priority and needs no code change.
EXPECT = {
    "Manta_DVBT2_DVBT018.bin": GENERIC,
}

SCENARIOS = {
    # scenario  emulator flags -- "normal" adds nothing, as run_normal.py does
    "normal": [],
    "hitkey": ["-hitkey", "-key", "0x0d", "-cmd", "printenv"],
}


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


def report(image, scenario, wanted, source, log, stop, log_name, injected):
    """Print one run's verdict; return the strings that were missing."""
    results = check(log, wanted)
    missing = [s for s, ok in results if not ok]
    print("=" * 70)
    print("SELF-TEST  %s  --  %s run" % (os.path.basename(image), scenario))
    print("=" * 70)
    for line in injected:
        print("  %s" % line)
    print("  UART bytes captured : %d" % len(log))
    print("  saved to            : %s" % log_name)
    print("  run ended with      : %s" % stop)
    print("  expectations from   : %s" % source)
    print("  required strings:")
    for s, ok in results:
        print("     [%s] %s%s" % ("x" if ok else " ", s, "" if ok else "   <-- MISSING"))
    print("  result: %s" % ("PASS" if not missing else
                            "FAIL (%d of %d missing)" % (len(missing), len(results))))
    print()
    return missing


def main():
    images = images_from_argv()
    if not images:
        print("ERROR: no flash images found (looked for *.bin in %s)" % HERE)
        return 2
    missing_files = [i for i in images if not os.path.exists(i)]
    if missing_files:
        for i in missing_files:
            print("ERROR: image not found: %s" % i)
        return 2

    scenarios = ["normal"] + (["hitkey"] if "--hitkey" in sys.argv else [])
    seconds = seconds_from_argv(240)   # per emulator run
    extra = passthrough_args()          # -cpu MODEL, -blk, -bootdelay N, ...

    print("Self-test plan: %d image(s) x %d scenario(s), %.0fs budget each"
          % (len(images), len(scenarios), seconds))
    for image in images:
        wanted, source = expectations_for(image)
        for scenario in scenarios:
            print("  %-32s %-7s %2d strings (%s)"
                  % (os.path.basename(image), scenario,
                     len(wanted.get(scenario, [])), source))
    print()
    if "--list" in sys.argv:
        return 0

    verdicts = []
    for image in images:
        wanted, source = expectations_for(image)
        stem = os.path.splitext(os.path.basename(image))[0]
        for scenario in scenarios:
            strings = wanted.get(scenario, [])
            log_name = "selftest_%s_%s.log" % (stem, scenario)
            args = ["-img", image] + SCENARIOS[scenario] + extra
            log, stop, injected = run(args, log_name, seconds=seconds)
            if not strings:
                print("  (no %s expectations for %s -- skipped)\n"
                      % (scenario, os.path.basename(image)))
                continue
            missing = report(image, scenario, strings, source,
                             log, stop, log_name, injected)
            verdicts.append((os.path.basename(image), scenario, missing))

    print("=" * 70)
    print("SUMMARY")
    print("=" * 70)
    failed = 0
    for name, scenario, missing in verdicts:
        if missing:
            failed += 1
            print("  FAIL  %-32s %-7s missing: %s"
                  % (name, scenario, ", ".join(repr(m) for m in missing)))
        else:
            print("  PASS  %-32s %-7s" % (name, scenario))
    print()
    if failed:
        print("SELF-TEST FAILED -- %d of %d run(s) missing expected output."
              % (failed, len(verdicts)))
        return 1
    print("SELF-TEST PASSED -- %d run(s), every expected string present."
          % len(verdicts))
    return 0


if __name__ == "__main__":
    sys.exit(main())
