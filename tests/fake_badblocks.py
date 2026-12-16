#!/usr/bin/env python3
"""
fake_badblocks.py - paced imitation of `badblocks -wsv` output (same byte layout as the real
tool: in-place progress redrawn with backspaces).  Lets the simulation run slowly enough to
watch, and inject errors.

Env:
  FAKE_BB_MBPS     speed to pretend (default 40 MB/s)
  FAKE_BB_ERRORS   "PATTERN:io:PCT:COUNT[,...]"  e.g. "0x55:read:40:2" -> 2 read errors at 40%
                   of the read-verify sweep of pattern 0x55.  io = write|read.
"""
import os
import sys
import time

args = sys.argv[1:]
pattern, outfile, dev, bs = "0xaa", None, args[-1], 4096
i = 0
while i < len(args) - 1:
    if args[i] == "-t":
        pattern = args[i + 1]; i += 1
    elif args[i] == "-o":
        outfile = args[i + 1]; i += 1
    elif args[i] == "-b":
        bs = int(args[i + 1]); i += 1
    elif args[i] == "-c":
        i += 1
    i += 1
size = os.path.getsize(dev)
mbps = float(os.environ.get("FAKE_BB_MBPS", 40))
errs_cfg = {}
for item in filter(None, os.environ.get("FAKE_BB_ERRORS", "").split(",")):
    p, io, pct, n = item.split(":")
    errs_cfg[(p, io)] = (float(pct), int(n))
out = sys.stdout
out.write("Checking for bad blocks in read-write mode\nFrom block 0 to %d\n" % (size // bs - 1))
out.flush()
errs = [0, 0, 0]
t_all = time.time()
for io in ("write", "read"):
    head = ("Testing with pattern %s: " % pattern) if io == "write" else "Reading and comparing: "
    out.write(head + " " * 8)
    steps = 400
    t0 = time.time()
    inj = errs_cfg.get((pattern, io))
    for k in range(steps + 1):
        pct = 100.0 * k / steps
        if inj and pct >= inj[0]:
            errs[0 if io == "read" else 1] += inj[1]
            for n in range(inj[1]):
                out.write("\b" * 60 + "\n%d\n" % (1234567 + n))
            if outfile:
                with open(outfile, "a") as fh:
                    fh.write("1234567\n")
            inj = None
        txt = "%6.2f%% done, %d:%02d elapsed. (%d/%d/%d errors)" % (pct, (time.time() - t0) // 60, (time.time() - t0) % 60, *errs)
        out.write(txt + "\b" * len(txt))
        out.flush()
        target = t0 + (size / 1e6 / mbps) * k / steps
        time.sleep(max(0, target - time.time()))
    out.write("\b" * 60 + "done" + " " * 40 + "\n")
out.write("Pass completed, %d bad blocks found. (%d/%d/%d errors)\n" % (sum(errs), *errs))
out.flush()
sys.exit(0)
