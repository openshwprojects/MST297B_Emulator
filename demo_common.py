#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Shared plumbing for the run_normal.py / run_hitkey.py demos.

Both demos drive the same emulator (mst297b_emu.py) and differ only in whether
simulated console input is fed to the UART receiver. Keeping the runner here
means the two scripts stay short enough to read at a glance.
"""
import os
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
EMU = os.path.join(HERE, "mst297b_emu.py")

# Boot stages worth reporting, in the order the firmware reaches them.
MILESTONES = [
    ("IPL memory BIST passed",      b"BIST0_OK"),
    ("U-Boot started",              b"U-Boot 2011.06"),
    ("autoboot prompt shown",       b"Hit any key to stop autoboot"),
    ("autoboot aborted by key",     b"k5ap#"),
    ("kernel image CRC verified",   b"CRC check success"),
    ("control handed to eCos",      b"Starting application at"),
    ("eCos driver init (Utopia)",   b"UtopiaInit"),
    ("SPI flash identified",        b"Flash is detected"),
    ("chip identity accepted",      b"Auth OK"),
    ("transport-stream front end",  b"<FWTSP> : RASP from"),
    ("MsOS software timers up",     b"Init Software Timer ok"),
    ("USB host stack reached",      b"Init chip K5AP"),
]


# Emulator flags that consume the next argument. Listed once so both the
# budget parser and the pass-through keep them together with their value --
# otherwise "-bootdelay 3" would be read as a three-second run.
# Must stay in step with mst297b_emu.py's own VALUE_FLAGS: this list decides
# which argument the demo forwards WITH its value, and the emulator's decides
# which it skips when looking for the wall-clock budget. When they drift, the
# flag's value is dropped here and then read as the budget there -- and
# "-flashid 5E4016" becomes float('inf'), so the run never terminates.
# selftest.validate_strings() cross-checks the two lists on every invocation.
# They are kept separate rather than imported because importing mst297b_emu has
# side effects (it constructs Riu(), which opens serial.log).
VALUE_FLAGS = ("-cpu", "-img", "-bootdelay", "-key", "-keyat", "-cmd",
               "-flashid", "-nullretv")


def seconds_from_argv(default=180):
    """First bare number on the command line is the wall-clock budget."""
    argv = sys.argv[1:]
    i = 0
    while i < len(argv):
        if argv[i] in VALUE_FLAGS:      # skip the flag's value, not a budget
            i += 2
            continue
        try:
            v = float(argv[i])
        except ValueError:
            i += 1
            continue
        if v > 0 and v == v and v != float('inf'):   # reject inf/nan/<=0
            return v
        i += 1
    return default


def passthrough_args():
    """Emulator flags given on the demo's command line.

    Demo-level options use a double dash (--early, --cmd) and are consumed by
    the demo script; emulator options use a single dash (-blk, -cpu, -noflash)
    and are forwarded verbatim, so the demos also cover the diagnostic runs.
    """
    out, argv = [], sys.argv[1:]
    i = 0
    while i < len(argv):
        a = argv[i]
        if a.startswith("-") and not a.startswith("--"):
            out.append(a)
            if a in VALUE_FLAGS and i + 1 < len(argv):   # flag takes a value
                out.append(argv[i + 1])
                i += 1
        i += 1
    return out


def run(extra_args, out_name, seconds=None):
    """Run the emulator, save its UART capture as out_name, return the results."""
    if not os.path.exists(EMU):
        sys.exit("ERROR: %s not found" % EMU)
    if seconds is None:
        seconds = seconds_from_argv()

    cmd = [sys.executable, "-u", EMU, str(seconds)] + list(extra_args)
    print("$ %s\n" % " ".join(cmd))

    # Stream the emulator's output as it appears instead of capturing it
    # silently -- these runs take a couple of minutes and a blank screen looks
    # like a hang. os.read() hands back whatever is available rather than
    # waiting for a full buffer, so the boot log scrolls live.
    proc = subprocess.Popen(cmd, cwd=HERE, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, bufsize=0)
    chunks = []
    fd = proc.stdout.fileno()
    while True:
        chunk = os.read(fd, 4096)
        if not chunk:
            break
        # Write the raw bytes: the firmware already emits CR LF, and going
        # through the text layer would translate the LF again and double-space
        # the whole boot log.
        sys.stdout.flush()
        sys.stdout.buffer.write(chunk)
        sys.stdout.buffer.flush()
        chunks.append(chunk.decode("latin-1", "replace"))
    proc.stdout.close()
    proc.wait()
    proc = subprocess.CompletedProcess(cmd, proc.returncode, "".join(chunks), "")
    print()

    # The emulator streams UART bytes to serial.log as they are produced, so the
    # capture is usable however the run ends -- including the current stop on a
    # call through an uninitialised driver callback.
    src = os.path.join(HERE, "serial.log")
    log = b""
    if os.path.exists(src):
        with open(src, "rb") as fh:
            log = fh.read()
        if log:                       # never overwrite a good log with an empty one
            shutil.copyfile(src, os.path.join(HERE, out_name))

    stop = next((ln for ln in proc.stdout.splitlines() if ln.startswith("stop:")),
                "stop: (not reported)")
    injected = [ln for ln in proc.stdout.splitlines() if ln.startswith("[input]")]
    return log, stop[len("stop: "):], injected


def report(title, log, stop, out_name, injected=()):
    print("=" * 70)
    print(title)
    print("=" * 70)
    for line in injected:
        print("  %s" % line)
    print("  UART bytes captured : %d" % len(log))
    print("  saved to            : %s" % out_name)
    print("  run ended with      : %s" % stop)
    print("  boot milestones reached:")
    for label, pat in MILESTONES:
        print("     [%s] %s" % ("x" if pat in log else " ", label))
    print()


def first_difference(a, b):
    """Byte offset where two captures diverge, or None if one is a prefix."""
    limit = min(len(a), len(b))
    for i in range(limit):
        if a[i] != b[i]:
            return i
    return None if len(a) == len(b) else limit
