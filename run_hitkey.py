#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Demo 2 of 2 -- interrupt autoboot and land on the U-Boot command prompt.

Pressing a key at "Hit any key to stop autoboot" works on the unmodified
firmware, but only with the right key: it must be Enter (CR, 0x0D). MStar
customised abortboot so that space, ESC, Ctrl-C and ordinary letters are read
and discarded without aborting -- a sweep of candidate keys is what turned this
up, after a space keypress appeared to do nothing at all.

Note that bootdelay=0 in the stored environment does NOT prevent this. U-Boot
still performs a zero-delay key check, so the prompt is abortable even though
the countdown never actually waits. (Passing -bootdelay 3 makes the countdown
visible -- the abort works identically either way.)

The board stops at "k5ap#" and accepts typed commands over the simulated UART.

    python run_hitkey.py                  press Enter, then run printenv
    python run_hitkey.py --cmd version    run a different command
    python run_hitkey.py -bootdelay 3     also widen the countdown window
"""
import os
import sys

from demo_common import HERE, first_difference, passthrough_args, report, run

cmds = [sys.argv[i + 1] for i, a in enumerate(sys.argv)
        if a == "--cmd" and i + 1 < len(sys.argv)] or ["printenv"]

args = ["-hitkey", "-key", "0x0d"]          # CR is the key that actually aborts
for c in cmds:
    args += ["-cmd", c]
args += passthrough_args()                  # e.g. -bootdelay 3, -blk, -cpu ...

log, stop, injected = run(args, "uart_hitkey.log")
report("KEY RUN -- Enter pressed at the autoboot prompt",
       log, stop, "uart_hitkey.log", injected)

print("-" * 70)
if b"k5ap#" in log:
    print("RESULT: autoboot interrupted -- U-Boot command prompt reached.")
    start = log.find(b"k5ap#")
    excerpt = log[start:start + 600].decode("latin-1")
    print()
    for line in excerpt.splitlines()[:20]:
        print("    " + line)
else:
    print("RESULT: autoboot completed; no command prompt was reached.")

base_path = os.path.join(HERE, "uart_normal.log")
if os.path.exists(base_path):
    with open(base_path, "rb") as fh:
        base = fh.read()
    print()
    print("-" * 70)
    print("COMPARISON vs uart_normal.log (no key pressed)")
    print("-" * 70)
    print("  baseline : %d bytes -- autoboots all the way into eCos" % len(base))
    print("  with key : %d bytes -- stops in U-Boot" % len(log))
    at = first_difference(base, log)
    if at is None:
        print("\n  Identical -- the keystroke changed nothing.")
    else:
        print("\n  Diverges at byte %d:" % at)
        print("    baseline: %r" % base[at:at + 64].decode("latin-1"))
        print("    with key: %r" % log[at:at + 64].decode("latin-1"))
else:
    print("\n(run run_normal.py first to get a baseline for comparison)")
