#!/usr/bin/env python3
"""
fake_smartctl.py - a stand-in for smartctl used by the simulation/tests.  It prints output
in the same layout as smartmontools 7.x for a typical enterprise SATA hard drive (ATA) so the real parsers
in burnin.py are exercised.  State per "disk" lives in $FAKE_SMART_DIR/<basename>.json.

Supported: -i -H -A -c -x -a -l selftest -t short|long -X  (and -d TYPE / other options ignored)

Test-harness helpers (edit the state of a fake disk):
    fake_smartctl.py --fake-set      DISK key=value [key=value ...]     e.g. attrs.realloc=5 temp=61
    fake_smartctl.py --fake-schedule DISK SECONDS key=value [...]       apply SECONDS from now
Keys: attrs.<realloc|pending|offline|crc|reported|realloc_event|poh|temp|ata_errors>, health,
      serial, short_s, long_s, fail_next (e.g. "read_failure"), size_bytes
Env:  FAKE_SMART_DIR (state dir), FAKE_SHORT_S / FAKE_LONG_S (default self-test durations)
"""
import fcntl
import json
import math
import os
import sys
import time

STATE_DIR = os.environ.get("FAKE_SMART_DIR", "/tmp/fake-smart")


def state_path(dev):
    return os.path.join(STATE_DIR, os.path.basename(dev) + ".json")


def default_state(dev):
    base = os.path.splitext(os.path.basename(dev))[0]
    size = os.path.getsize(dev) if os.path.isfile(dev) else 16000900661248
    return {"model": "WUH721816ALE6L4", "serial": ("SIM" + "".join(c for c in base.upper() if c.isalnum()))[:12],
            "firmware": "PCGNW680", "size_bytes": size, "health": "PASSED",
            "attrs": {"realloc": 0, "pending": 0, "offline": 0, "crc": 0, "reported": 0, "realloc_event": 0,
                      "poh": 9120, "temp": 34, "ata_errors": 0},
            "test": None, "log": [], "events": [],
            "short_s": float(os.environ.get("FAKE_SHORT_S", 4)),
            "long_s": float(os.environ.get("FAKE_LONG_S", 20)), "fail_next": None}


class Disk:
    """Load/lock/save the JSON state; apply scheduled events and finish tests lazily."""

    def __init__(self, dev):
        os.makedirs(STATE_DIR, exist_ok=True)
        self.path = state_path(dev)
        self.lock = open(self.path + ".lock", "w")
        fcntl.flock(self.lock, fcntl.LOCK_EX)
        try:
            with open(self.path) as fh:
                self.s = json.load(fh)
        except (OSError, ValueError):
            self.s = default_state(dev)
        self.advance()

    def advance(self):
        now = time.time()
        keep = []
        for ev in self.s["events"]:
            if ev["at"] <= now:
                for k, v in ev["set"].items():
                    apply_key(self.s, k, v)
            else:
                keep.append(ev)
        self.s["events"] = keep
        t = self.s["test"]
        if t and now >= t["start"] + t["dur"]:
            status = "Completed without error"
            if self.s.get("fail_next"):
                status = {"read_failure": "Completed: read failure"}.get(self.s["fail_next"], self.s["fail_next"])
                self.s["fail_next"] = None
            self.s["log"].insert(0, {"type": "Extended offline" if t["kind"] == "long" else "Short offline",
                                     "status": status, "hours": self.s["attrs"]["poh"]})
            self.s["test"] = None

    def save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(self.s, fh)
        os.replace(tmp, self.path)
        self.lock.close()


def apply_key(s, key, val):
    if key.startswith("attrs."):
        s["attrs"][key[6:]] = int(val)
    elif key in ("short_s", "long_s"):
        s[key] = float(val)
    elif key == "size_bytes":
        s[key] = int(val)
    else:
        s[key] = val


def attr_rows(s):
    a = s["attrs"]
    # (id, name, flags, value, worst, thresh, raw-string)
    return [(1, "Raw_Read_Error_Rate", "PO-R--", 100, 100, 16, "0"),
            (2, "Throughput_Performance", "P-S---", 134, 134, 54, "104"),
            (3, "Spin_Up_Time", "POS---", 100, 100, 24, "0 (Average 330)"),
            (4, "Start_Stop_Count", "-O--C-", 100, 100, 0, "11"),
            (5, "Reallocated_Sector_Ct", "PO--CK", max(1, 100 - a["realloc"]), max(1, 100 - a["realloc"]), 5, str(a["realloc"])),
            (7, "Seek_Error_Rate", "PO-R--", 100, 100, 67, "0"),
            (8, "Seek_Time_Performance", "P-S---", 128, 128, 20, "18"),
            (9, "Power_On_Hours", "-O--C-", 98, 98, 0, str(a["poh"])),
            (10, "Spin_Retry_Count", "PO--C-", 100, 100, 60, "0"),
            (12, "Power_Cycle_Count", "-O--CK", 100, 100, 0, "11"),
            (22, "Helium_Level", "PO---K", 100, 100, 25, "100"),
            (192, "Power-Off_Retract_Count", "-O--CK", 100, 100, 0, "262"),
            (193, "Load_Cycle_Count", "-O--C-", 100, 100, 0, "262"),
            (194, "Temperature_Celsius", "-O----", 180, 180, 0, "%d (Min/Max 20/46)" % a["temp"]),
            (196, "Reallocated_Event_Count", "-O--CK", 100, 100, 0, str(a["realloc_event"])),
            (197, "Current_Pending_Sector", "-O---K", max(1, 100 - a["pending"]), max(1, 100 - a["pending"]), 0, str(a["pending"])),
            (198, "Offline_Uncorrectable", "---R--", 100, 100, 0, str(a["offline"])),
            (199, "UDMA_CRC_Error_Count", "-O-R--", 100, 100, 0, str(a["crc"]))]


def out_info(s):
    return ("Copyright (C) 2002-23, Bruce Allen, Christian Franke, www.smartmontools.org\n\n"
            "=== START OF INFORMATION SECTION ===\n"
            "Model Family:     Western Digital Ultrastar DC HC550\n"
            "Device Model:     %s\nSerial Number:    %s\nFirmware Version: %s\n"
            "User Capacity:    {:,} bytes [{:.1f} TB]\n"
            "Sector Sizes:     512 bytes logical, 4096 bytes physical\n"
            "Rotation Rate:    7200 rpm\nForm Factor:      3.5 inches\n"
            "SMART support is: Available - device has SMART capability.\nSMART support is: Enabled\n\n"
            % (s["model"], s["serial"], s["firmware"])).replace("{:,}", "{:,}".format(s["size_bytes"])) \
        .replace("{:.1f}", "{:.1f}".format(s["size_bytes"] / 1e12))


def out_health(s):
    return ("=== START OF READ SMART DATA SECTION ===\nSMART overall-health self-assessment test result: %s\n\n"
            % s["health"])


def out_attrs(s, new_layout):
    if new_layout:
        h = "ID# ATTRIBUTE_NAME          FLAGS    VALUE WORST THRESH FAIL RAW_VALUE\n"
    else:
        h = "ID# ATTRIBUTE_NAME          FLAG     VALUE WORST THRESH TYPE      UPDATED  WHEN_FAILED RAW_VALUE\n"
    t = ("SMART Attributes Data Structure revision number: 16\n"
         "Vendor Specific SMART Attributes with Thresholds:\n" + h)
    for aid, name, fl, v, w, th, raw in attr_rows(s):
        if new_layout:
            t += "%3d %-24s %-8s %5d %5d %5d %-4s %s\n" % (aid, name, fl, v, w, th, "-", raw)
        else:
            t += "%3d %-24s 0x0005   %03d   %03d   %03d    Pre-fail  Always       -       %s\n" % (aid, name, v, w, th, raw)
    return t + "\n"


def remaining_pct(t):
    """Drives report remaining time in 10% steps: 90, 80 ... 10 (never 0 while running)."""
    frac = min(0.999, (time.time() - t["start"]) / t["dur"])
    return max(10, min(90, int(math.ceil((1 - frac) * 10)) * 10))


def out_capabilities(s):
    head = ("General SMART Values:\nOffline data collection status:  (0x82)\tOffline data collection activity\n"
            "\t\t\t\t\twas completed without error.\n")
    t = s["test"]
    if t:
        rem = remaining_pct(t)
        status = ("Self-test execution status:      (%4d)\tSelf-test routine in progress...\n"
                  "\t\t\t\t\t%d%% of test remaining.\n" % (240 + rem // 10, rem))
    else:
        status = ("Self-test execution status:      (   0)\tThe previous self-test routine completed\n"
                  "\t\t\t\t\twithout error or no self-test has ever \n\t\t\t\t\tbeen run.\n")
    return (head + status + "Total time to complete Offline \ndata collection: \t\t(  120) seconds.\n"
            "Short self-test routine \nrecommended polling time: \t (   2) minutes.\n"
            "Extended self-test routine\nrecommended polling time: \t (1514) minutes.\n\n")


def out_selftest_log(s):
    t = "SMART Self-test log structure revision number 1\nNum  Test_Description    Status                  Remaining  LifeTime(hours)  LBA_of_first_error\n"
    n = 1
    if s["test"]:
        rem = remaining_pct(s["test"])
        t += "# %d  %-19s Self-test routine in progress %d%%     %5d         -\n" % (
            n, "Extended offline" if s["test"]["kind"] == "long" else "Short offline", rem, s["attrs"]["poh"])
        n += 1
    for e in s["log"]:
        t += "# %d  %-19s %-25s 00%%     %5d         -\n" % (n, e["type"], e["status"], e["hours"])
        n += 1
    if n == 1:
        t += "No self-tests have been logged.  [To run self-tests, use: smartctl -t]\n"
    return t + "\n"


def main(argv):
    if argv and argv[0] in ("--fake-set", "--fake-schedule"):
        dev = argv[1]
        d = Disk(dev)
        if argv[0] == "--fake-set":
            for kv in argv[2:]:
                k, v = kv.split("=", 1)
                apply_key(d.s, k, v)
        else:
            at = time.time() + float(argv[2])
            d.s["events"].append({"at": at, "set": dict(kv.split("=", 1) for kv in argv[3:])})
        d.save()
        return 0
    dev = argv[-1]
    args = argv[:-1]
    if not os.path.exists(dev):
        sys.stdout.write("Smartctl open device: %s failed: No such device\n" % dev)
        return 2
    d = Disk(dev)
    s = d.s
    out, rc = "smartctl 7.4 2023-08-01 r5530 [x86_64-linux-6.12.0] (FAKE)\n", 0
    i = 0
    flags = set()
    while i < len(args):
        a = args[i]
        if a in ("-d", "-l", "-t", "-T"):
            val = args[i + 1]
            i += 1
            if a == "-l":
                flags.add("l:" + val)
            elif a == "-t":
                flags.add("t:" + val)
        else:
            flags.add(a)
        i += 1
    if "-i" in flags or "-x" in flags or "-a" in flags:
        out += out_info(s)
    if "-H" in flags or "-x" in flags or "-a" in flags:
        out += out_health(s)
    if "-c" in flags or "-x" in flags or "-a" in flags:
        out += out_capabilities(s)
    if "-A" in flags or "-x" in flags or "-a" in flags:
        out += ("=== START OF READ SMART DATA SECTION ===\n" if "-H" not in flags and "-x" not in flags else "") \
            + out_attrs(s, "-x" in flags)
    if "-x" in flags:
        out += ("SMART Extended Comprehensive Error Log Version: 1 (1 sectors)\n%s\n"
                % ("Device Error Count: %d\n" % s["attrs"]["ata_errors"] if s["attrs"]["ata_errors"] else "No Errors Logged"))
    if "-x" in flags or "-a" in flags or "l:selftest" in flags:
        out += out_selftest_log(s)
    if "t:short" in flags or "t:long" in flags:
        kind = "long" if "t:long" in flags else "short"
        if s["test"]:
            out += "Can't start self-test without aborting current test\n"
            rc = 4
        else:
            dur = s["long_s"] if kind == "long" else s["short_s"]
            s["test"] = {"kind": kind, "start": time.time(), "dur": dur}
            out += ("=== START OF OFFLINE IMMEDIATE AND SELF-TEST SECTION ===\n"
                    "Sending command: \"Execute SMART %s self-test routine immediately in off-line mode\".\n"
                    "Drive command \"Execute SMART %s self-test routine immediately in off-line mode\" successful.\n"
                    "Testing has begun.\nPlease wait %d minutes for test to complete.\n" % (kind.capitalize(), kind.capitalize(), 1))
    if "-X" in flags:
        if s["test"]:
            s["log"].insert(0, {"type": "Extended offline" if s["test"]["kind"] == "long" else "Short offline",
                                "status": "Aborted by host", "hours": s["attrs"]["poh"]})
        s["test"] = None
        out += "Self-testing aborted!\n"
    d.save()
    sys.stdout.write(out)
    if s["health"] != "PASSED" and ("-H" in flags or "-x" in flags):
        rc |= 8
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
