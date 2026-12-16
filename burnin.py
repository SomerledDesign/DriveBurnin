#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
burnin.py - destructive multi-drive burn-in tool with a detachable curses dashboard.

Written for burning in a batch of large SATA hard drives on a Linux server,
but it works with any SATA/SAS disk that smartctl and badblocks can talk to.

Per drive the worker runs these phases (each one optional, see burnin.conf):

    baseline   smartctl -x snapshot (saved; everything is compared against it later)
    short      SMART short self-test
    long       SMART extended self-test (polled)
    badblocks  badblocks -wsv, one invocation per pattern (write + read-verify)
    final_long SMART extended self-test again
    verdict    final snapshot, baseline-vs-final delta, PASS / FAIL

Architecture
------------
  * `start` validates the drives, asks for confirmation, writes <log_dir>/run-*/run.json and
    spawns ONE DETACHED WORKER PROCESS PER DRIVE (new session, so a closed terminal or a
    dropped SSH connection cannot kill it).  Workers are independent: one failing drive
    never stops the others.
  * Each worker keeps <run>/<serial>/state.json up to date (atomic rewrites).
  * `attach` / `status` only READ those files, so the dashboard can be closed and re-opened
    at any time ('q' detaches; the tests keep running).
  * `resume` re-spawns workers for any drive that is not finished (after a reboot, crash or
    abort).  A phase restarts from its beginning; completed badblocks patterns are kept
    (badblocks runs once per pattern, so only the interrupted pattern restarts).

Python 3 standard library only.  Needs: smartmontools, e2fsprogs (badblocks), util-linux (lsblk).
"""

import argparse
import collections
import configparser
import curses
import datetime
import email.message
import email.utils
import errno
import fcntl
import html
import json
import os
import re
import select
import shlex
import shutil
import signal
import smtplib
import ssl
import stat
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request

VERSION = "1.2.0"
SELF = os.path.abspath(__file__)
HERE = os.path.dirname(SELF)

# Phase names, in execution order.  "verdict" always runs last and is implicit.
ALL_PHASES = ["baseline", "short", "long", "badblocks", "final_long"]
PHASE_LABEL = {"baseline": "base", "short": "short", "long": "long",
               "badblocks": "bblk", "final_long": "final", "verdict": "verd"}
# Statuses after which a drive is finished (a resume will not touch them).
FINAL_STATUSES = ("passed", "failed")

# SMART attribute IDs the pass/fail logic and the dashboard care about.
ATTR_REALLOC = 5
ATTR_POH = 9
ATTR_REPORTED_UNC = 187
ATTR_REALLOC_EVENT = 196
ATTR_PENDING = 197
ATTR_OFFLINE_UNC = 198
ATTR_CRC = 199
TEMP_ATTR_IDS = (194, 190)
# Attributes always shown in the baseline-vs-final table (others only if they changed).
REPORT_ATTRS = [1, 5, 7, 9, 10, 187, 188, 190, 194, 196, 197, 198, 199, 200]

# --------------------------------------------------------------------------------------
# Configuration.  Every key has a default here, so a missing key in burnin.conf is fine.
# --------------------------------------------------------------------------------------
DEFAULTS = {
    "drives": {
        "drives": "",
        "auto_detect": "no",
        "auto_model_filter": "WUH721816",
    },
    "test": {
        "mode": "full",
        "phases": "baseline, short, long, badblocks, final_long",
        "full_patterns": "0xaa, 0x55, 0xff, 0x00",
        "quick_pattern": "0x00",
        "assumed_mb_s": "200",
        "fail_fast": "yes",
    },
    "badblocks": {
        "block_size": "4096",
        "blocks_at_once": "16384",
        "extra_args": "",
    },
    "smart": {
        "device_type": "",
        "extra_args": "",
        "poll_selftest_s": "60",
        "poll_smart_s": "60",
    },
    "temperature": {
        "warn_c": "50",
        "abort_c": "60",
        "action": "pause",
        "resume_c": "55",
        "max_pause_hours": "12",
    },
    "criteria": {
        "max_new_reallocated": "0",
        "max_new_pending": "0",
        "max_new_offline_uncorrectable": "0",
        "max_new_crc": "0",
        "max_new_reported_uncorrect": "0",
        "max_badblocks_errors": "0",
        "max_final_pending": "0",
        "max_new_ata_errors": "-1",
        "require_smart_health_passed": "yes",
    },
    "paths": {
        "log_dir": "/var/log/drive-burnin",
    },
    "display": {
        "refresh_s": "3",
        "bar_style": "solid",
        "disable_blanking": "yes",
    },
    "tools": {
        "smartctl": "smartctl",
        "badblocks": "badblocks",
    },
    "notify": {
        "enabled": "no",
        "name": "",
        "hostname": "",
        "secrets": "notify.secrets",
        "on_fail": "yes",
        "on_temp_warn": "yes",
        "on_temp_pause": "yes",
        "on_temp_abort": "yes",
        "on_stall": "yes",
        "on_crash": "yes",
        "on_phase": "no",
        "on_pattern": "yes",
        "on_finish": "yes",
        "on_digest": "yes",
        "digest": "daily",
        "digest_at": "08:00",
        "digest_every_h": "24",
        "stall_minutes": "30",
        "rate_limit_minutes": "30",
        "kuma_heartbeat_minutes": "5",
        "http_timeout_s": "10",
        "poll_s": "10",
        "email": "no",
        "email_from": "",
        "email_to": "",
        "email_smtp_host": "",
        "email_smtp_port": "587",
        "email_smtp_tls": "starttls",
        "email_smtp_user": "",
        "email_smtp_password_file": "",
        "email_sendmail": "",
        "email_subject_prefix": "[burn-in]",
        "ntfy": "no",
        "ntfy_url": "",
        "ntfy_token_file": "",
        "pushover": "no",
        "pushover_url": "https://api.pushover.net/1/messages.json",
        "telegram": "no",
        "telegram_api": "https://api.telegram.org",
        "telegram_chat_id": "",
        "discord": "no",
        "slack": "no",
        "ha": "no",
        "ha_url": "",
        "ha_service": "notify.notify",
        "kuma": "no",
        "webhook": "no",
        "webhook_header": "",
        "serverstatus": "no",
        "serverstatus_dir": "/etc/serverstatus",
        "serverstatus_maintenance_flag": "maintenance",
        "serverstatus_fault_flag": "",
    },
}


class Cfg:
    """Typed accessors over a {section: {key: str}} dict (this is what run.json stores)."""

    def __init__(self, data):
        self.d = data

    def s(self, sec, key):
        return str(self.d.get(sec, {}).get(key, DEFAULTS[sec][key])).strip()

    def i(self, sec, key):
        return int(float(self.s(sec, key)))

    def f(self, sec, key):
        return float(self.s(sec, key))

    def b(self, sec, key):
        return self.s(sec, key).lower() in ("1", "yes", "true", "on", "y")

    def lst(self, sec, key):
        raw = self.s(sec, key).replace("\n", ",")
        return [x.strip() for x in raw.split(",") if x.strip()]


def default_conf_path():
    return os.environ.get("BURNIN_CONF") or os.path.join(HERE, "burnin.conf")


def load_config(path, overrides=None):
    """Read burnin.conf (INI).  Returns a Cfg.  `overrides` = {(section, key): value}."""
    cp = configparser.ConfigParser(inline_comment_prefixes=("#", ";"), interpolation=None)
    cp.optionxform = str  # keep key case
    if path and os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                cp.read_file(fh)
        except configparser.Error as exc:
            die("cannot parse %s: %s" % (path, str(exc).replace("\n", " ")))
    elif path and path != default_conf_path():
        die("config file not found: %s" % path)
    data = {sec: dict(kv) for sec, kv in DEFAULTS.items()}
    for sec in cp.sections():
        if sec not in DEFAULTS:
            print("warning: unknown config section [%s] ignored" % sec, file=sys.stderr)
            continue
        for key, val in cp.items(sec):
            if key not in DEFAULTS[sec]:
                print("warning: unknown key '%s' in [%s] ignored" % (key, sec), file=sys.stderr)
            data[sec][key] = val
    for (sec, key), val in (overrides or {}).items():
        data[sec][key] = val
    # Environment overrides for the tool paths (handy for tests / simulation).
    if os.environ.get("SMARTCTL"):
        data["tools"]["smartctl"] = os.environ["SMARTCTL"]
    if os.environ.get("BADBLOCKS"):
        data["tools"]["badblocks"] = os.environ["BADBLOCKS"]
    return Cfg(data)


# --------------------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------------------
def die(msg, code=1):
    print("burnin: error: %s" % msg, file=sys.stderr)
    sys.exit(code)


def fmt_dur(sec):
    """Compact duration: 45s, 12m05s, 5h12m, 4d02h."""
    if sec is None:
        return "--"
    sec = int(max(0, sec))
    if sec < 60:
        return "%ds" % sec
    if sec < 3600:
        return "%dm%02ds" % (sec // 60, sec % 60)
    if sec < 86400:
        return "%dh%02dm" % (sec // 3600, (sec % 3600) // 60)
    return "%dd%02dh" % (sec // 86400, (sec % 86400) // 3600)


def fmt_size(nbytes):
    """Decimal units, like drive makers use (16.0 TB)."""
    n = float(nbytes or 0)
    for unit in ("B", "KB", "MB", "GB", "TB", "PB"):
        if n < 1000 or unit == "PB":
            return ("%.1f %s" % (n, unit)) if unit != "B" else ("%d B" % n)
        n /= 1000.0


def fmt_clock(epoch, with_date=True):
    if not epoch:
        return "--"
    t = time.localtime(epoch)
    return time.strftime("%a %m-%d %H:%M" if with_date else "%H:%M:%S", t)


def atomic_write_json(path, obj):
    """Write JSON so a reader never sees a half-written file."""
    tmp = "%s.tmp.%d" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, indent=1, sort_keys=True)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def atomic_write_text(path, text):
    """Write text so a reader never sees a half-written file."""
    tmp = "%s.tmp.%d" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def read_json(path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def safe_name(text):
    return re.sub(r"[^A-Za-z0-9._-]", "_", text)


def pid_alive(pid):
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
    except OSError as exc:
        return exc.errno == errno.EPERM
    try:  # PIDs get recycled after a reboot: check it still looks like us
        with open("/proc/%d/cmdline" % int(pid), "rb") as fh:
            return b"burnin" in fh.read()
    except OSError:
        return True


def run_cmd(argv, timeout=60, env=None):
    """Run a command, return (returncode, combined text).  Never raises on failure."""
    try:
        res = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             timeout=timeout, env=env, universal_newlines=True,
                             errors="replace")
        return res.returncode, res.stdout
    except FileNotFoundError:
        return -127, "command not found: %s" % argv[0]
    except subprocess.TimeoutExpired:
        return -124, "timeout running: %s" % " ".join(argv)
    except OSError as exc:
        return -126, "cannot run %s: %s" % (argv[0], exc)


def which(prog):
    return shutil.which(prog) if os.sep not in prog else (prog if os.access(prog, os.X_OK) else None)


# --------------------------------------------------------------------------------------
# smartctl wrapper and parsers
# --------------------------------------------------------------------------------------
class Smart:
    """Thin wrapper around smartctl for one device.  All parsing lives in static methods
    so they can be unit-tested against canned text."""

    def __init__(self, cfg, dev):
        self.cfg, self.dev = cfg, dev
        self.prog = shlex.split(cfg.s("tools", "smartctl"))

    def argv(self, *args):
        a = list(self.prog)
        if self.cfg.s("smart", "device_type"):
            a += ["-d", self.cfg.s("smart", "device_type")]
        a += shlex.split(self.cfg.s("smart", "extra_args"))
        return a + list(args) + [self.dev]

    def run(self, *args, **kw):
        """Returns (rc, text).  smartctl's exit code is a bit mask; bits 0-1 mean the
        command itself failed (bad option / cannot open device)."""
        return run_cmd(self.argv(*args), timeout=kw.get("timeout", 180))

    def run_ok(self, *args, **kw):
        rc, text = self.run(*args, **kw)
        if rc < 0 or rc & 3:     # <0: could not run it; bits 0-1: smartctl itself failed
            raise RuntimeError("smartctl %s failed (rc=%d): %s" % (" ".join(args), rc, text.strip()[-300:]))
        return text

    # ---- parsers ----------------------------------------------------------------
    ATTR_RE = re.compile(r"^\s*(\d+)\s+(\S+)\s+(\S+)\s+(\d+)\s+(\d+)\s+(\d+)\s+(.*)$")

    @staticmethod
    def parse_attrs(text):
        """-A / -x attribute table -> {id: {name, value, worst, thresh, raw}}.
        Handles both layouts (old 'TYPE UPDATED WHEN_FAILED RAW' and new 'FLAGS ... FAIL RAW')."""
        out = {}
        in_table = False
        for line in text.splitlines():
            if line.startswith("ID#") and "ATTRIBUTE_NAME" in line:
                in_table = True
                continue
            if not in_table:
                continue
            if not line.strip():
                if out:
                    break
                continue
            m = Smart.ATTR_RE.match(line)
            if not m:
                continue
            toks = m.group(7).split()
            raw = 0
            for idx, tok in enumerate(toks):
                if tok in ("-", "In_the_past", "FAILING_NOW"):
                    rest = toks[idx + 1:]
                    if rest:
                        mm = re.match(r"-?\d+", rest[0])
                        raw = int(mm.group(0)) if mm else 0
                    break
            out[int(m.group(1))] = {"name": m.group(2), "value": int(m.group(4)),
                                    "worst": int(m.group(5)), "thresh": int(m.group(6)),
                                    "raw": raw}
        return out

    @staticmethod
    def parse_health(text):
        m = re.search(r"overall-health self-assessment test result:\s*(\w+)", text)
        if m:
            return m.group(1).upper()
        m = re.search(r"SMART Health Status:\s*(\w+)", text)  # SCSI/SAS layout
        return m.group(1).upper() if m else "UNKNOWN"

    @staticmethod
    def parse_temp(text, attrs=None):
        for aid in TEMP_ATTR_IDS:
            if attrs and aid in attrs:
                return attrs[aid]["raw"] & 0xFFFF if attrs[aid]["raw"] > 255 else attrs[aid]["raw"]
        m = re.search(r"Current Temperature:\s+(\d+)", text)
        return int(m.group(1)) if m else None

    @staticmethod
    def parse_ata_errors(text):
        m = re.search(r"Device Error Count:\s+(\d+)", text)
        if m:
            return int(m.group(1))
        m = re.search(r"ATA Error Count:\s+(\d+)", text)
        return int(m.group(1)) if m else 0

    @staticmethod
    def parse_info(text):
        def grab(label):
            m = re.search(r"^%s:\s*(.+?)\s*$" % label, text, re.M)
            return m.group(1) if m else ""
        size = 0
        m = re.search(r"User Capacity:\s+([\d,\.]+)\s+bytes", text)
        if m:
            size = int(m.group(1).replace(",", "").replace(".", ""))
        return {"model": grab("Device Model") or grab("Product") or grab("Model Number"),
                "serial": grab("Serial Number") or grab("Serial number"),
                "firmware": grab("Firmware Version") or grab("Revision"),
                "sectors": grab("Sector Sizes") or grab("Sector Size"),
                "rotation": grab("Rotation Rate"),
                "size_bytes": size}

    @staticmethod
    def parse_selftest_status(text):
        """From `smartctl -c`.  Returns dict(in_progress, remaining_pct, code)."""
        m = re.search(r"Self-test execution status:\s*\(\s*(\d+)\)", text)
        code = int(m.group(1)) if m else 0
        in_prog = (code >> 4) == 15
        rem = None
        if in_prog:
            mm = re.search(r"(\d+)% of test remaining", text)
            rem = int(mm.group(1)) if mm else (code & 15) * 10
        return {"in_progress": in_prog, "remaining_pct": rem, "code": code}

    @staticmethod
    def parse_polling_minutes(text):
        out = {}
        m = re.search(r"Short self-test routine\s*recommended polling time:\s*\(\s*(\d+)\)", text)
        if m:
            out["short"] = int(m.group(1)) * 60
        m = re.search(r"Extended self-test routine\s*recommended polling time:\s*\(\s*(\d+)\)", text)
        if m:
            out["long"] = int(m.group(1)) * 60
        return out

    SELFTEST_RE = re.compile(r"^#\s*(\d+)\s+(.+?)\s{2,}(.+?)\s+(\d+)%\s+(\d+)\s+(\S+)\s*$")

    @staticmethod
    def parse_selftest_log(text):
        """-l selftest -> list of dicts, newest first."""
        out = []
        for line in text.splitlines():
            m = Smart.SELFTEST_RE.match(line)
            if m:
                out.append({"num": int(m.group(1)), "type": m.group(2).strip(),
                            "status": m.group(3).strip(), "remaining": int(m.group(4)),
                            "hours": int(m.group(5)), "lba": m.group(6)})
        return out

    # ---- convenience calls ---------------------------------------------------------
    def snapshot(self):
        """Full `smartctl -x` text plus parsed summary."""
        text = self.run_ok("-x")
        return text, self.summarise(text)

    def quick(self):
        """Cheap poll: attributes + health."""
        text = self.run_ok("-A", "-H")
        return self.summarise(text)

    def summarise(self, text):
        attrs = self.parse_attrs(text)
        return {"attrs": {str(k): v for k, v in attrs.items()},
                "health": self.parse_health(text),
                "temp": self.parse_temp(text, attrs),
                "ata_errors": self.parse_ata_errors(text),
                "taken": time.time()}

    def selftest_state(self):
        text = self.run_ok("-c")
        st = self.parse_selftest_status(text)
        st["polling"] = self.parse_polling_minutes(text)
        return st

    def selftest_log(self):
        return self.parse_selftest_log(self.run_ok("-l", "selftest"))

    def info(self):
        return self.parse_info(self.run_ok("-i"))


def attr_raw(summary, attr_id):
    """Raw value of a SMART attribute from a summary dict (0 if the drive lacks it)."""
    a = (summary or {}).get("attrs", {}).get(str(attr_id))
    return a["raw"] if a else 0


def compute_delta(base, cur):
    """Counters that matter, current minus baseline (and absolute pending)."""
    return {
        "realloc": attr_raw(cur, ATTR_REALLOC) - attr_raw(base, ATTR_REALLOC),
        "realloc_event": attr_raw(cur, ATTR_REALLOC_EVENT) - attr_raw(base, ATTR_REALLOC_EVENT),
        "pending": attr_raw(cur, ATTR_PENDING) - attr_raw(base, ATTR_PENDING),
        "pending_abs": attr_raw(cur, ATTR_PENDING),
        "offline": attr_raw(cur, ATTR_OFFLINE_UNC) - attr_raw(base, ATTR_OFFLINE_UNC),
        "crc": attr_raw(cur, ATTR_CRC) - attr_raw(base, ATTR_CRC),
        "reported": attr_raw(cur, ATTR_REPORTED_UNC) - attr_raw(base, ATTR_REPORTED_UNC),
        "ata_errors": (cur or {}).get("ata_errors", 0) - (base or {}).get("ata_errors", 0),
    }


def evaluate(cfg, delta, bb, health, final):
    """Apply the pass/fail criteria.  Returns a list of human-readable failure reasons
    (empty list = nothing wrong so far).  A tolerance of -1 disables that check."""
    why = []

    def chk(value, key, label):
        tol = cfg.i("criteria", key)
        if tol >= 0 and value > tol:
            why.append("%s increased by %d (allowed %d)" % (label, value, tol))

    chk(delta["realloc"], "max_new_reallocated", "Reallocated_Sector_Ct")
    chk(delta["pending"], "max_new_pending", "Current_Pending_Sector")
    chk(delta["offline"], "max_new_offline_uncorrectable", "Offline_Uncorrectable")
    chk(delta["crc"], "max_new_crc", "UDMA_CRC_Error_Count")
    chk(delta["reported"], "max_new_reported_uncorrect", "Reported_Uncorrect")
    chk(delta["ata_errors"], "max_new_ata_errors", "ATA error log count")
    bb_total = bb["read"] + bb["write"] + bb["corrupt"]
    tol = cfg.i("criteria", "max_badblocks_errors")
    if tol >= 0 and bb_total > tol:
        why.append("badblocks errors %d/%d/%d read/write/corrupt (allowed %d)"
                   % (bb["read"], bb["write"], bb["corrupt"], tol))
    if final:
        tol = cfg.i("criteria", "max_final_pending")
        if tol >= 0 and delta["pending_abs"] > tol:
            why.append("%d pending sector(s) remain at the end (allowed %d)" % (delta["pending_abs"], tol))
    if cfg.b("criteria", "require_smart_health_passed") and health not in ("PASSED", "OK", "UNKNOWN"):
        why.append("SMART overall health is %s" % health)
    return why


# --------------------------------------------------------------------------------------
# badblocks output parsing
# --------------------------------------------------------------------------------------
# badblocks -s prints (with no newline, redrawing in place using backspaces):
#   "Testing with pattern 0xaa:   12.34% done, 3:21 elapsed. (0/0/0 errors)\b\b\b..."
#   "Reading and comparing:   12.34% done, 3:21 elapsed. (0/0/0 errors)\b\b\b..."
#   "Pass completed, 0 bad blocks found. (0/0/0 errors)"
BB_SPLIT = re.compile(r"[\r\n\x08]+")
BB_PROGRESS = re.compile(r"([\d.]+)% done,\s*([\d:]+) elapsed\.\s*\((\d+)/(\d+)/(\d+) errors\)")
BB_PASS_DONE = re.compile(r"Pass completed,\s*(\d+) bad blocks found\.\s*\((\d+)/(\d+)/(\d+) errors\)")


class BadblocksParser:
    """Incremental parser: feed() raw bytes, get back a list of events:
       ("io", "write"|"read")   a new write or read-verify sweep started
       ("progress", pct, (read_err, write_err, corrupt_err))
       ("done", (read_err, write_err, corrupt_err))
       ("text", token)          anything else (bad block numbers, warnings)"""

    def __init__(self):
        self.buf = ""

    def feed(self, data):
        self.buf += data.decode("utf-8", "replace") if isinstance(data, bytes) else data
        parts = BB_SPLIT.split(self.buf)
        self.buf = parts.pop()  # last piece may be incomplete
        events = []
        for tok in parts:
            tok = tok.strip()
            if not tok or tok == "done":
                continue
            events.extend(self._token(tok))
        return events

    def flush(self):
        tok, self.buf = self.buf.strip(), ""
        return self._token(tok) if tok and tok != "done" else []

    @staticmethod
    def _token(tok):
        ev = []
        m = BB_PASS_DONE.search(tok)
        if m:
            return [("done", (int(m.group(2)), int(m.group(3)), int(m.group(4))))]
        if tok.startswith("Testing with"):
            ev.append(("io", "write"))
        elif tok.startswith("Reading and comparing"):
            ev.append(("io", "read"))
        m = BB_PROGRESS.search(tok)
        if m:
            ev.append(("progress", float(m.group(1)),
                       (int(m.group(3)), int(m.group(4)), int(m.group(5)))))
        elif not ev:
            ev.append(("text", tok))
        return ev


# --------------------------------------------------------------------------------------
# The per-drive worker (runs detached, one process per drive)
# --------------------------------------------------------------------------------------
class Stop(Exception):
    """User asked us to stop (SIGTERM / abort)."""


class PhaseFail(Exception):
    """The current phase failed; the drive's verdict will be FAIL."""


class FailFast(PhaseFail):
    """A pass/fail criterion tripped and fail_fast is on."""


def set_pdeathsig():
    """Child (badblocks) dies if the worker dies, so no orphan keeps writing to a disk."""
    try:
        import ctypes
        ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG
    except Exception:
        pass


class Worker:
    def __init__(self, run_dir, serial):
        self.run_dir = run_dir
        self.runinfo = read_json(os.path.join(run_dir, "run.json"))
        if not self.runinfo:
            die("no run.json in %s" % run_dir)
        self.cfg = Cfg(self.runinfo["config"])
        self.simulate = bool(self.runinfo.get("simulate"))
        recs = [d for d in self.runinfo["drives"] if d["serial"] == serial]
        if not recs:
            die("serial %s is not part of run %s" % (serial, run_dir))
        self.rec = recs[0]
        self.serial = serial
        self.ddir = os.path.join(run_dir, safe_name(serial))
        os.makedirs(self.ddir, exist_ok=True)
        self.state_path = os.path.join(self.ddir, "state.json")
        self.size = int(self.rec["size_bytes"])
        self.mode = self.runinfo["mode"]
        self.patterns = list(self.runinfo["patterns"])
        self.plan = [p for p in ALL_PHASES if p in self.runinfo["phases"]]
        self.st = read_json(self.state_path) or self.new_state()
        self.stop = False
        self.last_save = 0.0
        self.smart = None
        self.dev = None
        self.proc = None
        self.lock_fd = None
        self.paused_accum = 0.0          # seconds spent thermally paused (excluded from rates)
        self.mono0 = time.monotonic()
        self.trav_t0 = 0.0               # active-time at start of the current sweep
        self.trav_frac = 0.0
        self.short_est = 120.0
        self.rate_samples = collections.deque()

    def notify(self, event, **extra):
        """Queue an alert.  Never raises, never blocks the test for more than a flush."""
        info = snapshot_drive(self.st)
        info.update(extra)
        emit_notify(self.cfg, self.run_dir, event, info=info)

    # ---- state -------------------------------------------------------------------
    def new_state(self):
        return {
            "serial": self.serial, "model": self.rec.get("model", ""),
            "size_bytes": self.size, "dev": self.rec.get("dev", ""),
            "by_id": self.rec.get("by_id", ""), "mode": self.mode,
            "status": "queued", "phase": None,
            "phases": {p: {"status": "pending"} for p in self.plan + ["verdict"]},
            "plan": self.plan, "patterns": self.patterns, "patterns_done": [],
            "pat_idx": 0, "pat_total": len(self.patterns), "pattern": "", "io": "",
            "phase_frac": 0.0, "overall_frac": 0.0, "mbps": 0.0,
            "t_started": None, "t_updated": time.time(),
            "eta_phase_at": None, "eta_total_at": None,
            "temp": None, "temp_max": None, "warnings": [],
            "baseline": None, "current": None, "final": None,
            "delta": compute_delta(None, None),
            "bb": {"read": 0, "write": 0, "corrupt": 0},
            "bb_done": {"read": 0, "write": 0, "corrupt": 0},
            "pass_secs": [], "pid": None, "resumes": 0,
            "verdict": None, "fail_reasons": [], "last_event": "", "last_event_ts": 0,
            "last_event_level": "info", "short_est": 120.0,
        }

    def active(self):
        """Seconds of 'active' time, not counting thermal pauses."""
        return time.monotonic() - self.mono0 - self.paused_accum

    def save(self, force=False):
        now = time.time()
        if not force and now - self.last_save < 1.0:
            return
        self.last_save = now
        self.st["t_updated"] = now
        self.st["pid"] = os.getpid()
        self.recompute()
        atomic_write_json(self.state_path, self.st)

    def log(self, msg, level="info", event=True):
        line = "%s  %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
        with open(os.path.join(self.ddir, "worker.log"), "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
        if event:
            self.st["last_event"] = msg
            self.st["last_event_ts"] = time.time()
            self.st["last_event_level"] = level

    # ---- progress / ETA model ------------------------------------------------------
    def unit(self, phase):
        """Work units, 1 unit = one full sweep of the disk."""
        return {"baseline": 0.001, "short": 0.002, "long": 1.0, "final_long": 1.0,
                "badblocks": 2.0 * max(1, len(self.patterns)), "verdict": 0.001}[phase]

    def pass_est(self):
        """Seconds for one sweep of the whole disk, from measurements when we have them."""
        ps = self.st["pass_secs"][-6:]
        if ps:
            return sum(ps) / len(ps)
        el = self.active() - self.trav_t0
        if self.trav_frac > 0.02 and el > 30:
            return el / self.trav_frac
        return self.size / (self.cfg.f("test", "assumed_mb_s") * 1e6)

    def unit_secs(self, phase):
        if phase == "short":
            return self.st.get("short_est", 120.0)
        if phase in ("baseline", "verdict"):
            return 10.0
        return self.unit(phase) * self.pass_est()

    def recompute(self):
        st = self.st
        plan = self.plan + ["verdict"]
        total = sum(self.unit(p) for p in plan)
        cur = st["phase"]
        frac = st["phase_frac"]
        done = 0.0
        rem = 0.0
        for p in plan:
            if st["phases"][p]["status"] == "done":
                done += self.unit(p)
            elif p == cur and st["status"] in ("running", "paused"):
                done += frac * self.unit(p)
                rem += (1.0 - frac) * self.unit_secs(p)
            else:
                rem += self.unit_secs(p)
        st["overall_frac"] = min(1.0, done / total) if total else 0.0
        now = time.time()
        if st["status"] in ("running", "paused") and cur:
            st["eta_phase_at"] = now + (1.0 - frac) * self.unit_secs(cur)
            st["eta_total_at"] = now + rem
        else:
            st["eta_phase_at"] = st["eta_total_at"] = None

    def set_progress(self, frac, **kw):
        self.st["phase_frac"] = max(0.0, min(1.0, frac))
        self.st.update(kw)
        self.save()

    # ---- helpers -------------------------------------------------------------------
    def sleep(self, seconds):
        """Interruptible sleep (raises Stop on SIGTERM)."""
        end = time.monotonic() + seconds
        while True:
            if self.stop:
                raise Stop()
            left = end - time.monotonic()
            if left <= 0:
                return
            time.sleep(min(0.5, left))

    def call(self, fn, *args, **kw):
        """Retry a smartctl call a few times; a drive that stays silent is a FAIL."""
        last = None
        for attempt in range(3):
            try:
                return fn(*args, **kw)
            except RuntimeError as exc:
                last = exc
                self.log("smartctl problem (try %d/3): %s" % (attempt + 1, exc), "warn")
                self.sleep(5 if self.simulate else 15)
        raise PhaseFail("drive not responding to smartctl: %s" % last)

    def refresh_smart(self):
        """Cheap SMART poll: update live counters, temperature and deltas in the state."""
        cur = self.call(self.smart.quick)
        st = self.st
        # quick() reads only -A -H, so the ATA error-log count is carried over from the baseline
        cur["ata_errors"] = (st["baseline"] or {}).get("ata_errors", 0)
        st["current"] = cur
        st["delta"] = compute_delta(st["baseline"], cur)
        t = cur.get("temp")
        if t is not None:
            st["temp"] = t
            st["temp_max"] = max(st["temp_max"] or 0, t)
            warn = "temp %dC >= %dC" % (t, self.cfg.i("temperature", "warn_c"))
            if t >= self.cfg.i("temperature", "warn_c"):
                if warn.split(" ")[0] + " " not in " ".join(st["warnings"]):
                    st["warnings"] = [w for w in st["warnings"] if not w.startswith("temp")] + [warn]
                    self.log("WARNING: " + warn, "warn")
                    self.notify("temp_warn", temp=t, warn_c=self.cfg.i("temperature", "warn_c"))
            else:
                st["warnings"] = [w for w in st["warnings"] if not w.startswith("temp")]
        return cur

    def check_live(self):
        """Evaluate pass/fail criteria on the live counters.  Sticky: once tripped, stays."""
        st = self.st
        why = evaluate(self.cfg, st["delta"], st["bb"], (st["current"] or {}).get("health", "UNKNOWN"), final=False)
        new = [w for w in why if w not in st["fail_reasons"]]
        if new:
            st["fail_reasons"].extend(new)
            for w in new:
                self.log("FAIL CRITERION: " + w, "fail")
            self.save(True)
        if st["fail_reasons"] and self.cfg.b("test", "fail_fast"):
            raise FailFast("; ".join(st["fail_reasons"]))

    def thermal_check(self, proc=None, abort_selftest=False):
        """Called after each SMART poll.  At >= abort_c either abort the phase or pause
        until the drive cools below resume_c.  Returns True if a pause happened."""
        t = self.st["temp"]
        limit = self.cfg.i("temperature", "abort_c")
        if t is None or t < limit:
            return False
        if self.cfg.s("temperature", "action").lower() == "abort":
            self.notify("temp_abort", temp=t, abort_c=limit)
            raise PhaseFail("temperature %dC reached the abort limit (%dC)" % (t, limit))
        resume_c = self.cfg.i("temperature", "resume_c")
        self.log("TOO HOT (%dC >= %dC): pausing until <= %dC" % (t, limit, resume_c), "warn")
        self.notify("temp_pause", temp=t, abort_c=limit, resume_c=resume_c)
        if proc is not None:
            os.kill(proc.pid, signal.SIGSTOP)
        if abort_selftest:
            self.smart.run("-X")
        self.st["status"] = "paused"
        self.save(True)
        t0 = time.monotonic()
        try:
            while True:
                self.sleep(5 if self.simulate else 20)
                self.refresh_smart()
                self.save()
                if self.st["temp"] is not None and self.st["temp"] <= resume_c:
                    break
                if time.monotonic() - t0 > self.cfg.f("temperature", "max_pause_hours") * 3600:
                    raise PhaseFail("drive stayed above %dC for %s h" % (resume_c, self.cfg.s("temperature", "max_pause_hours")))
        finally:
            self.paused_accum += time.monotonic() - t0
            if proc is not None and proc.poll() is None:
                os.kill(proc.pid, signal.SIGCONT)
        self.st["status"] = "running"
        self.log("cooled to %dC, resuming" % self.st["temp"])
        self.save(True)
        return True

    # ---- phases --------------------------------------------------------------------
    def phase_baseline(self):
        text, summ = self.call(self.smart.snapshot)
        with open(os.path.join(self.ddir, "smart-baseline.txt"), "w", encoding="utf-8") as fh:
            fh.write(text)
        st = self.st
        st["baseline"] = summ
        st["current"] = summ
        st["delta"] = compute_delta(summ, summ)
        if summ["temp"] is not None:
            st["temp"] = st["temp_max"] = summ["temp"]
        polling = Smart.parse_polling_minutes(text)
        if "short" in polling:
            st["short_est"] = float(max(60, polling["short"]))
        if summ["health"] not in ("PASSED", "OK") and self.cfg.b("criteria", "require_smart_health_passed"):
            raise PhaseFail("SMART health is %s at baseline" % summ["health"])
        pend = attr_raw(summ, ATTR_PENDING)
        realloc = attr_raw(summ, ATTR_REALLOC)
        self.log("baseline saved: health=%s realloc=%d pending=%d poh=%d temp=%s" %
                 (summ["health"], realloc, pend, attr_raw(summ, ATTR_POH), summ["temp"]))
        if pend:
            st["warnings"].append("baseline has %d pending sectors" % pend)
        self.set_progress(1.0)

    def phase_short(self):
        self.selftest("short", "short")

    def phase_long(self):
        self.selftest("long", "long")

    def phase_final_long(self):
        self.selftest("long", "final_long")

    def selftest(self, kind, phase):
        """Run a SMART self-test and poll it.  Never overlaps with badblocks (phases are
        strictly sequential inside one worker)."""
        ph = self.st["phases"][phase]
        poll = self.cfg.f("smart", "poll_selftest_s")
        if kind == "short":
            poll = min(poll, 10)
        restarts = 0
        while True:
            s = self.call(self.smart.selftest_state)
            before = []
            if s["in_progress"] and ph.get("selftest_started"):
                self.log("re-attaching to %s self-test already running on the drive" % kind)
                t_begin = ph["selftest_started"]
            else:
                if s["in_progress"]:
                    self.log("another self-test is running on the drive; aborting it first", "warn")
                    self.smart.run("-X")
                    self.sleep(3)
                before = self.call(self.smart.selftest_log)
                rc, out = self.smart.run("-t", kind)
                if rc < 0 or rc & 3:
                    raise PhaseFail("could not start %s self-test: %s" % (kind, out.strip()[-200:]))
                t_begin = time.time()
                ph["selftest_started"] = t_begin
                self.log("started SMART %s self-test" % kind)
                self.save(True)
            seen_running = s["in_progress"]
            self.trav_t0, self.trav_frac = self.active(), 0.0
            last_rem, t_change = None, time.time()
            pass_t0 = self.active()
            while True:
                self.sleep(poll)
                s = self.call(self.smart.selftest_state)
                cur = self.refresh_smart()
                if s["in_progress"]:
                    seen_running = True
                    rem = s["remaining_pct"] if s["remaining_pct"] is not None else 0
                    if rem != last_rem:
                        last_rem, t_change = rem, time.time()
                    # The drive reports in 10% steps: interpolate inside a step so the bar moves.
                    step_secs = max(1.0, self.pass_est() / 10.0) if kind == "long" else 15.0
                    frac = (100 - rem) / 100.0 + min(0.099, (time.time() - t_change) / step_secs / 10.0)
                    frac = min(frac, 0.995)
                    self.trav_frac = frac
                    el = max(1.0, self.active() - pass_t0)
                    self.set_progress(frac, mbps=(self.size * frac / el / 1e6) if kind == "long" else 0.0,
                                      io="read" if kind == "long" else "", pattern="")
                    self.check_live()
                    if self.thermal_check(abort_selftest=True):
                        restarts += 1
                        self.log("self-test was aborted for cooling; restarting it from 0%", "warn")
                        break  # restart outer loop
                    continue
                # Not running any more: did it ever run?  (short tests can finish between polls)
                log_now = self.call(self.smart.selftest_log)
                if not seen_running and log_now == before and time.time() - t_begin < 60:
                    continue
                top = log_now[0] if log_now else None
                if top is None:
                    raise PhaseFail("%s self-test left no entry in the self-test log" % kind)
                status = top["status"]
                if status.startswith("Completed without error"):
                    if kind == "long":
                        self.st["pass_secs"].append(self.active() - pass_t0)
                    self.log("%s self-test completed without error" % kind)
                    self.set_progress(1.0)
                    self.check_live()
                    return
                if (status.startswith("Aborted") or status.startswith("Interrupted")) and restarts < 3:
                    restarts += 1
                    self.log("self-test was interrupted (%s); restarting" % status, "warn")
                    break
                raise PhaseFail("%s self-test: %s" % (kind, status))
            # fell out of inner loop -> start the test again
            ph.pop("selftest_started", None)

    def bb_command(self, pattern):
        cfg = self.cfg
        cmd = shlex.split(cfg.s("tools", "badblocks"))
        cmd += ["-wsv", "-b", str(cfg.i("badblocks", "block_size")),
                "-c", str(cfg.i("badblocks", "blocks_at_once")),
                "-t", "random" if pattern == "random" else pattern,
                "-o", os.path.join(self.ddir, "badblocks-badlist-%s.txt" % pattern)]
        cmd += shlex.split(cfg.s("badblocks", "extra_args"))
        return cmd + [self.dev]

    def phase_badblocks(self):
        st = self.st
        st["pat_total"] = len(self.patterns)
        poll = self.cfg.f("smart", "poll_smart_s")
        bs = self.cfg.i("badblocks", "block_size")
        if self.size // bs >= 2 ** 32:
            raise PhaseFail("disk has %d blocks of %d bytes; badblocks needs < 2^32 - raise block_size"
                            % (self.size // bs, bs))
        for idx, pat in enumerate(self.patterns):
            if idx in st["patterns_done"]:
                continue
            st["pat_idx"], st["pattern"] = idx, pat
            self.rate_samples.clear()
            self.log("badblocks pattern %d/%d (%s): %s" % (idx + 1, len(self.patterns), pat,
                                                           " ".join(shlex.quote(c) for c in self.bb_command(pat))))
            self.run_bb_pattern(idx, pat, poll)
            st["patterns_done"].append(idx)
            self.set_progress((idx + 1) / float(len(self.patterns)))
            self.refresh_smart()
            self.check_live()
            self.save(True)

    def run_bb_pattern(self, idx, pat, poll):
        st = self.st
        N = len(self.patterns)
        log_path = os.path.join(self.ddir, "badblocks.log")
        parser = BadblocksParser()
        cmd = self.bb_command(pat)
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     stdin=subprocess.DEVNULL, preexec_fn=set_pdeathsig)
        fd = self.proc.stdout.fileno()
        io, last_logged_pct = "write", -10.0
        last_poll = time.monotonic()
        final_errs = None
        tail = collections.deque(maxlen=8)
        self.trav_t0, self.trav_frac = self.active(), 0.0
        st["io"] = "write"
        lf = open(log_path, "a", encoding="utf-8")
        lf.write("\n==== %s pattern %d/%d %s ====\n" % (time.strftime("%F %T"), idx + 1, N, pat))
        try:
            while True:
                if self.stop:
                    raise Stop()
                r, _, _ = select.select([fd], [], [], 1.0)
                events = []
                if r:
                    data = os.read(fd, 65536)
                    if not data:
                        events = parser.flush()
                        self._bb_events(events, idx, N, lf, tail)
                        break
                    events = parser.feed(data)
                elif self.proc.poll() is not None:
                    break
                final_errs = self._bb_events(events, idx, N, lf, tail) or final_errs
                if events and sum(st["bb"].values()) > 0:
                    self.check_live()  # raises FailFast when tolerance exceeded and fail_fast is on
                if time.monotonic() - last_poll >= poll:
                    last_poll = time.monotonic()
                    self.refresh_smart()
                    self.check_live()
                    self.thermal_check(proc=self.proc)
                self.save()
        except BaseException:
            self._kill_child()
            raise
        finally:
            lf.close()
        rc = self.proc.wait()
        self.proc = None
        if self.stop:
            raise Stop()
        if final_errs is None:
            raise PhaseFail("badblocks pattern %s ended without a 'Pass completed' line (rc=%d): %s"
                            % (pat, rc, " | ".join(tail)))
        self._bb_set(final_errs)
        for k, v in zip(("read", "write", "corrupt"), final_errs):
            st["bb_done"][k] += v
        st["bb"] = dict(st["bb_done"])
        if rc != 0:
            raise PhaseFail("badblocks exited with status %d: %s" % (rc, " | ".join(tail)))
        self.log("pattern %d/%d (%s) finished: errors r/w/c = %d/%d/%d" %
                 (idx + 1, N, pat, final_errs[0], final_errs[1], final_errs[2]))
        self.notify("pattern", pat_idx=idx + 1, pat_total=N, pattern=pat,
                    bb="%d/%d/%d" % (final_errs[0], final_errs[1], final_errs[2]))

    def _bb_events(self, events, idx, N, lf, tail):
        """Apply parsed badblocks events to the state.  Returns final error tuple on 'done'."""
        st = self.st
        final = None
        for ev in events:
            kind = ev[0]
            if kind == "io":
                if self.trav_frac >= 0.99:  # previous sweep finished: record its duration
                    st["pass_secs"].append(self.active() - self.trav_t0)
                st["io"] = ev[1]
                self.trav_t0, self.trav_frac = self.active(), 0.0
                self.rate_samples.clear()
                lf.write("-- %s sweep\n" % ev[1])
            elif kind == "progress":
                pct, errs = ev[1], ev[2]
                io_idx = 0 if st["io"] == "write" else 1
                self.trav_frac = pct / 100.0
                cum = (idx * 2 + io_idx + pct / 100.0) * self.size
                now = self.active()
                self.rate_samples.append((now, cum))
                while len(self.rate_samples) > 2 and now - self.rate_samples[0][0] > 90:
                    self.rate_samples.popleft()
                t0, c0 = self.rate_samples[0]
                mbps = (cum - c0) / (now - t0) / 1e6 if now - t0 >= 5 else st["mbps"]
                self._bb_set(errs)
                self.set_progress((idx + (io_idx * 50.0 + pct / 2.0) / 100.0) / N, mbps=mbps)
                if pct - getattr(self, "_last_logged", -10) >= 5 or pct < getattr(self, "_last_logged", -10):
                    self._last_logged = pct
                    lf.write("%s %6.2f%%  errors %d/%d/%d  %.0f MB/s\n" % (st["io"], pct, errs[0], errs[1], errs[2], mbps))
                    lf.flush()
            elif kind == "done":
                final = ev[1]
                lf.write("Pass completed: errors r/w/c = %d/%d/%d\n" % ev[1])
                if self.trav_frac >= 0.99:
                    st["pass_secs"].append(self.active() - self.trav_t0)
            else:
                lf.write("%s\n" % ev[1])
                tail.append(ev[1][:80])
                if re.match(r"^\d+$", ev[1]):
                    self.log("badblocks reports bad block #%s" % ev[1], "fail")
        return final

    def _bb_set(self, errs):
        """st['bb'] is the running total: finished patterns + the pattern in progress."""
        d = self.st["bb_done"]
        self.st["bb"] = {"read": d["read"] + errs[0], "write": d["write"] + errs[1],
                         "corrupt": d["corrupt"] + errs[2]}

    def _kill_child(self):
        p = self.proc
        if p and p.poll() is None:
            try:
                os.kill(p.pid, signal.SIGCONT)  # a stopped process ignores SIGTERM until continued
                p.terminate()
                try:
                    p.wait(10)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait()
            except OSError:
                pass
        self.proc = None

    def phase_verdict(self):
        st = self.st
        why = list(st["fail_reasons"])
        try:
            text, summ = self.call(self.smart.snapshot)
            with open(os.path.join(self.ddir, "smart-final.txt"), "w", encoding="utf-8") as fh:
                fh.write(text)
            st["final"], st["current"] = summ, summ
            st["delta"] = compute_delta(st["baseline"], summ)
            if summ["temp"] is not None:
                st["temp"] = summ["temp"]
            bb = st["bb"]
            if st["baseline"]:
                why += [w for w in evaluate(self.cfg, st["delta"], bb, summ["health"], final=True) if w not in why]
        except PhaseFail as exc:
            why.append("could not read final SMART data: %s" % exc)
        failed_phases = [p for p, v in st["phases"].items() if v["status"] == "failed"]
        for p in failed_phases:
            if st["phases"][p].get("detail", "").startswith("criteria exceeded"):
                continue            # already listed individually
            msg = "phase %s failed: %s" % (p, st["phases"][p].get("detail", ""))
            if msg not in why:
                why.append(msg)
        st["fail_reasons"] = why
        st["verdict"] = "FAIL" if why else "PASS"
        st["status"] = "failed" if why else "passed"
        st["phase_frac"] = 1.0
        st["phases"]["verdict"] = {"status": "done", "t_end": time.time(), "t_start": time.time()}
        self.log("VERDICT: %s%s" % (st["verdict"], (" - " + "; ".join(why)) if why else ""),
                 "fail" if why else "ok")
        self.save(True)
        if st["verdict"] == "FAIL":
            self.notify("fail", reasons=why, verdict="FAIL")
        atomic_write_json(os.path.join(self.ddir, "verdict.json"),
                          {"serial": self.serial, "verdict": st["verdict"], "reasons": why,
                           "delta": st["delta"], "bb": st["bb"], "when": time.time()})

    # ---- main ------------------------------------------------------------------------
    def acquire_lock(self):
        self.lock_fd = open(os.path.join(self.ddir, "worker.lock"), "w")
        try:
            fcntl.flock(self.lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            die("a worker for %s is already running" % self.serial)

    def resolve_device(self):
        """Find the block device for this drive by *serial / by-id* (never trust /dev/sdX
        across reboots) and prove it is the same drive."""
        rec = self.rec
        if self.simulate:
            self.dev = rec["dev"]
        else:
            dev = None
            if rec.get("by_id") and os.path.exists(rec["by_id"]):
                dev = os.path.realpath(rec["by_id"])
            else:
                for node in list_disks(get_lsblk()):
                    if (node.get("serial") or "").strip() == self.serial:
                        dev = node["path"]
            if not dev:
                raise PhaseFail("cannot find the drive with serial %s (unplugged?)" % self.serial)
            self.dev = dev
            info = inspect_disk(dev, get_lsblk(), system_context())
            # A drive the user confirmed by serial at start may legitimately still carry old
            # signatures; the system disk is never allowed, and an unconfirmed drive must
            # not have been mounted / pooled behind our back.
            if info["hard"] or (not self.rec.get("confirmed") and (info["mounted"] or info["zpool"])):
                raise PhaseFail("refusing to continue: %s" % "; ".join(info["hard"] and [info["hard"]] or
                                                                      info["mounted"] + info["zpool"]))
        self.smart = Smart(self.cfg, self.dev)
        got = self.call(self.smart.info)
        if got["serial"] and got["serial"] != self.serial:
            raise PhaseFail("device %s has serial %s, expected %s - refusing" % (self.dev, got["serial"], self.serial))
        self.st["dev"] = self.dev

    def begin(self, phase):
        ph = self.st["phases"][phase]
        ph.update({"status": "running", "t_start": time.time()})
        ph.pop("detail", None)
        self.st.update({"phase": phase, "phase_frac": 0.0, "status": "running"})
        if phase != "badblocks":
            self.st.update({"io": "", "pattern": ""})
        self.log("=== phase %s started ===" % phase)
        self.save(True)

    def finish(self, phase, ok, detail=""):
        ph = self.st["phases"][phase]
        ph.update({"status": "done" if ok else "failed", "t_end": time.time()})
        if not ok:
            self.st["frac_at_end"] = self.st["phase_frac"]   # where the failed phase stopped (dashboard)
        if detail:
            ph["detail"] = detail
        self.log("=== phase %s %s ===" % (phase, "done" if ok else "FAILED: " + detail), "info" if ok else "fail")
        self.save(True)
        if ok and phase not in ("verdict",):
            self.notify("phase", phase=phase)

    def on_signal(self, signum, frame):
        self.stop = True

    def run(self):
        self.acquire_lock()
        signal.signal(signal.SIGTERM, self.on_signal)
        signal.signal(signal.SIGINT, self.on_signal)
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        st = self.st
        if st["t_started"] is None:
            st["t_started"] = time.time()
        else:
            st["resumes"] += 1
        # Time spent in finished sweeps carries over a resume via pass_secs.
        st["status"] = "running"
        self.log("worker pid %d started (mode %s, resumes so far %d)" % (os.getpid(), self.mode, st["resumes"]))
        try:
            try:
                self.resolve_device()
                for phase in self.plan:
                    if st["phases"][phase]["status"] == "done":
                        continue
                    self.begin(phase)
                    try:
                        getattr(self, "phase_" + phase)()
                    except FailFast:
                        self.finish(phase, False, "criteria exceeded (see fail reasons)")
                        break
                    except PhaseFail as exc:
                        self.finish(phase, False, str(exc))
                        if self.cfg.b("test", "fail_fast") or phase == "baseline":
                            break
                        continue
                    self.finish(phase, True)
                self.begin("verdict")
                self.phase_verdict()
            except Stop:
                self.log("stopped on request - run 'burnin.sh resume' to continue", "warn")
                st["status"] = "aborted"
                self.save(True)
            except PhaseFail as exc:   # resolve_device() problems
                st["fail_reasons"].append(str(exc))
                self.log("FATAL: %s" % exc, "fail")
                self.begin("verdict")
                self.phase_verdict()
        except Exception as exc:       # a bug or an unexpected OS error: keep state, allow resume
            self.log("INTERNAL ERROR: %s\n%s" % (exc, traceback.format_exc()), "fail")
            st["status"] = "error"
            self.save(True)
            self.notify("crash", detail=str(exc), phase=st.get("phase"))
        finally:
            self._kill_child()
            self.save(True)
        if st["status"] in FINAL_STATUSES:
            try:
                build_reports(self.run_dir)
            except Exception as exc:
                self.log("report generation failed: %s" % exc, "warn", event=False)


# --------------------------------------------------------------------------------------
# Disk discovery and safety checks
# --------------------------------------------------------------------------------------
LSBLK_COLS = "NAME,PATH,TYPE,SERIAL,MODEL,SIZE,ROTA,RM,TRAN,PTTYPE,FSTYPE,MOUNTPOINTS,PKNAME,WWN"
HARD_MOUNTS = ("/", "/boot", "/boot/efi", "/boot/firmware")


def get_lsblk():
    """lsblk -J tree.  $LSBLK_JSON can point at a canned file (used by the unit tests)."""
    if os.environ.get("LSBLK_JSON"):
        return read_json(os.environ["LSBLK_JSON"], {"blockdevices": []})
    for cols in (LSBLK_COLS, LSBLK_COLS.replace("MOUNTPOINTS", "MOUNTPOINT")):
        rc, out = run_cmd(["lsblk", "-b", "-J", "-o", cols])
        if rc == 0:
            try:
                return json.loads(out)
            except ValueError:
                pass
    return {"blockdevices": []}


def walk(node):
    """Yield node and every descendant."""
    yield node
    for ch in node.get("children") or []:
        for sub in walk(ch):
            yield sub


def node_mounts(node):
    mp = node.get("mountpoints", node.get("mountpoint"))
    if isinstance(mp, str):
        mp = [mp]
    return [m for m in (mp or []) if m]


def list_disks(js):
    """Whole disks only (no loop, ram, zram, optical, partitions)."""
    out = []
    for n in js.get("blockdevices", []):
        if n.get("type") == "disk" and not re.match(r"(loop|ram|zram|sr|zd|nbd)", n.get("name", "")):
            if not n.get("path"):
                n["path"] = "/dev/" + n["name"]
            out.append(n)
    return out


def system_context():
    """Things lsblk cannot tell us: zpools, LVM, md, swap and what / lives on."""
    ctx = {"zpools": {}, "root_pool": None, "pvs": {}, "mdstat": "", "swaps": ""}
    if os.environ.get("BURNIN_NO_SYSCTX"):
        return ctx
    rc, out = run_cmd(["findmnt", "-no", "SOURCE,FSTYPE", "/"])
    if rc == 0 and out.split()[-1:] == ["zfs"]:
        ctx["root_pool"] = out.split()[0].split("/")[0]
    if which("zpool"):
        rc, out = run_cmd(["zpool", "status", "-P"])
        if rc == 0:
            pool = None
            for line in out.splitlines():
                m = re.match(r"\s*pool:\s*(\S+)", line)
                if m:
                    pool = m.group(1)
                    ctx["zpools"].setdefault(pool, set())
                for tok in line.split():
                    if tok.startswith("/dev/") and pool:
                        ctx["zpools"][pool].add(os.path.realpath(tok))
    if which("pvs"):
        rc, out = run_cmd(["pvs", "--noheadings", "-o", "pv_name,vg_name"])
        if rc == 0:
            for line in out.splitlines():
                parts = line.split()
                if len(parts) == 2:
                    ctx["pvs"][os.path.realpath(parts[0])] = parts[1]
    for key, path in (("mdstat", "/proc/mdstat"), ("swaps", "/proc/swaps")):
        try:
            with open(path) as fh:
                ctx[key] = fh.read()
        except OSError:
            pass
    return ctx


def inspect_disk(path, js, ctx):
    """Safety analysis of one whole disk.  Returns a dict:
         hard      str|None  holds the running system -> never allowed
         mounted   [str]     mounted / swap
         parts     [str]     partitions, partition table, filesystem/RAID/LVM/ZFS signatures
         zpool     [str]     member of an imported zpool, or LVM / md use
       `flags` = everything that needs the user to type the serial number."""
    real = os.path.realpath(path)
    disk = None
    for n in list_disks(js):
        if os.path.realpath(n.get("path", "/dev/" + n["name"])) == real:
            disk = n
    res = {"hard": None, "mounted": [], "parts": [], "zpool": [], "node": disk}
    if disk is None:
        res["parts"].append("not found in lsblk as a whole disk")
        res["flags"] = list(res["parts"])
        return res
    members = {real}
    for n in walk(disk):
        members.add(os.path.realpath(n.get("path", "/dev/" + n["name"])))
        for mp in node_mounts(n):
            if mp in HARD_MOUNTS:
                res["hard"] = "it holds the running system (%s is mounted from it)" % mp
            elif mp == "[SWAP]":
                res["mounted"].append("swap is active on %s" % n["name"])
            else:
                res["mounted"].append("%s is mounted at %s" % (n["name"], mp))
    parts = [n["name"] for n in (disk.get("children") or []) if n.get("type") == "part"]
    if parts:
        res["parts"].append("has partitions: %s" % ", ".join(parts))
    if disk.get("pttype"):
        res["parts"].append("has a %s partition table" % disk["pttype"])
    for n in walk(disk):
        if n.get("fstype") and n["fstype"] != "swap":
            res["parts"].append("%s carries a '%s' signature" % (n["name"], n["fstype"]))
    for pool, paths in ctx["zpools"].items():
        if members & paths:
            res["zpool"].append("is part of the zpool '%s'" % pool)
            if pool == ctx.get("root_pool"):
                res["hard"] = "it is part of the root pool '%s'" % pool
    for pv, vg in ctx["pvs"].items():
        if pv in members:
            res["zpool"].append("is an LVM physical volume in VG '%s'" % vg)
    for n in walk(disk):
        if re.search(r"\b%s\b" % re.escape(n["name"]), ctx.get("mdstat", "")):
            res["zpool"].append("is used by an md RAID array")
            break
    res["flags"] = res["mounted"] + res["parts"] + res["zpool"]
    return res


def by_id_for(dev):
    """Stable /dev/disk/by-id name for a device (prefers ata-, then wwn-, then anything)."""
    real = os.path.realpath(dev)
    best = None
    d = "/dev/disk/by-id"
    try:
        names = sorted(os.listdir(d))
    except OSError:
        return ""
    for name in names:
        if "-part" in name or name.startswith("nvme-eui"):
            continue
        if os.path.realpath(os.path.join(d, name)) == real:
            rank = 0 if name.startswith("ata-") else 1 if name.startswith("wwn-") else 2
            if best is None or rank < best[0]:
                best = (rank, os.path.join(d, name))
    return best[1] if best else ""


def describe_drive(spec, cfg, simulate):
    """Turn one config entry (by-id path, /dev/sdX or bare serial) into a drive record.
    Raises ValueError with a readable message if it cannot be resolved."""
    spec = spec.strip()
    rec = {"spec": spec, "flags": [], "hard": None}
    if simulate:
        path = os.path.abspath(spec)
        if not os.path.isfile(path):
            raise ValueError("simulated disk %s is not a file" % spec)
        info = Smart(cfg, path).info()
        rec.update(dev=path, by_id="", model=info["model"], serial=info["serial"] or safe_name(os.path.basename(path)),
                   size_bytes=os.path.getsize(path), firmware=info["firmware"], sectors=info["sectors"])
        return rec
    js = get_lsblk()
    ctx = system_context()
    node = None
    if spec.startswith("/dev/"):
        real = os.path.realpath(spec)
        for n in list_disks(js):
            if os.path.realpath(n["path"]) == real:
                node = n
        if node is None:
            raise ValueError("%s is not a whole disk (give the disk, never a partition)" % spec)
    else:
        for n in list_disks(js):
            if (n.get("serial") or "").strip().lower() == spec.lower():
                node = n
        if node is None:
            raise ValueError("no whole disk with serial '%s' found" % spec)
    ins = inspect_disk(node["path"], js, ctx)
    info = {}
    if which(shlex.split(cfg.s("tools", "smartctl"))[0]):
        try:
            info = Smart(cfg, node["path"]).info()
        except RuntimeError:
            info = {}
    serial = (info.get("serial") or node.get("serial") or "").strip()
    if not serial:
        if not (ins["hard"] or ins["flags"]):
            raise ValueError("%s has no readable serial number; refusing" % spec)
        serial = "NOSERIAL-" + node["name"]      # still lets us print a proper REFUSED/in-use message
    rec.update(dev=node["path"], by_id=by_id_for(node["path"]),
               model=info.get("model") or (node.get("model") or "").strip(),
               serial=serial, size_bytes=int(node.get("size") or info.get("size_bytes") or 0),
               firmware=info.get("firmware", ""), sectors=info.get("sectors", ""),
               flags=ins["flags"], hard=ins["hard"], rota=node.get("rota"))
    return rec


def auto_detect(cfg):
    """List candidate disks.  Returns (candidates, skipped[(name, reason)]).  Only disks
    with NO flag at all are candidates, so a boot or used disk is never auto-selected."""
    js, ctx = get_lsblk(), system_context()
    filt = cfg.s("drives", "auto_model_filter").lower()
    cands, skipped = [], []
    for n in list_disks(js):
        label = "%s (%s %s)" % (n["path"], (n.get("model") or "?").strip(), (n.get("serial") or "?").strip())
        rota = str(n.get("rota")).lower() in ("1", "true")
        if filt and filt not in (n.get("model") or "").lower():
            skipped.append((label, "model does not match auto_model_filter '%s'" % filt))
            continue
        if not rota:
            skipped.append((label, "not a rotating disk"))
            continue
        ins = inspect_disk(n["path"], js, ctx)
        if ins["hard"] or ins["flags"]:
            skipped.append((label, ins["hard"] or "; ".join(ins["flags"])))
            continue
        cands.append(n)
    return cands, skipped


# --------------------------------------------------------------------------------------
# Plan / time estimates
# --------------------------------------------------------------------------------------
def run_settings(cfg, mode=None):
    mode = (mode or cfg.s("test", "mode")).lower()
    if mode not in ("full", "quick"):
        die("test.mode must be 'full' or 'quick', not '%s'" % mode)
    patterns = cfg.lst("test", "full_patterns") if mode == "full" else [cfg.s("test", "quick_pattern")]
    for p in patterns:
        if p != "random" and not re.match(r"^(0x[0-9a-fA-F]+|\d+)$", p):
            die("bad badblocks pattern '%s' (use 0xAA style hex, or 'random')" % p)
    phases = [p for p in cfg.lst("test", "phases")]
    for p in phases:
        if p not in ALL_PHASES:
            die("unknown phase '%s' in test.phases (valid: %s)" % (p, ", ".join(ALL_PHASES)))
    if "baseline" not in phases:
        phases.insert(0, "baseline")   # the delta comparison needs it
    phases = [p for p in ALL_PHASES if p in phases]
    return mode, patterns, phases


def estimate(cfg, size_bytes, phases, patterns, rate_mb_s=None):
    """{phase: seconds} and total, assuming a flat average rate."""
    rate = (rate_mb_s or cfg.f("test", "assumed_mb_s")) * 1e6
    sweep = size_bytes / rate
    est = {"baseline": 10, "short": 120, "long": sweep, "final_long": sweep,
           "badblocks": 2 * len(patterns) * sweep}
    est = {p: est[p] for p in phases}
    return est, sum(est.values())


# --------------------------------------------------------------------------------------
# Run directory handling
# --------------------------------------------------------------------------------------
def log_dir_of(cfg):
    return cfg.s("paths", "log_dir")


def latest_run(log_dir):
    cur = os.path.join(log_dir, "current")
    if os.path.islink(cur) or os.path.isdir(cur):
        rd = os.path.realpath(cur)
        if os.path.isfile(os.path.join(rd, "run.json")):
            return rd
    try:
        runs = sorted(d for d in os.listdir(log_dir) if d.startswith("run-"))
    except OSError:
        return None
    return os.path.join(log_dir, runs[-1]) if runs else None


def load_states(run_dir, run=None):
    run = run or read_json(os.path.join(run_dir, "run.json"), {})
    states = []
    for rec in run.get("drives", []):
        st = read_json(os.path.join(run_dir, safe_name(rec["serial"]), "state.json"))
        states.append(st or {"serial": rec["serial"], "model": rec.get("model", ""), "status": "queued",
                             "size_bytes": rec.get("size_bytes", 0), "dev": rec.get("dev", ""),
                             "phases": {}, "plan": run.get("phases", []), "phase_frac": 0.0,
                             "overall_frac": 0.0, "delta": compute_delta(None, None),
                             "bb": {"read": 0, "write": 0, "corrupt": 0}, "warnings": [],
                             "fail_reasons": [], "pat_total": len(run.get("patterns", [])), "pat_idx": 0})
    return states


def effective_status(st, now=None):
    """Adds 'stalled' when a worker claims to run but its process is gone (reboot/crash)."""
    now = now or time.time()
    s = st.get("status", "queued")
    if s in ("running", "paused") and not pid_alive(st.get("pid")):
        return "stalled"
    return s


def spawn_worker(run_dir, serial):
    ddir = os.path.join(run_dir, safe_name(serial))
    os.makedirs(ddir, exist_ok=True)
    out = open(os.path.join(ddir, "worker.out"), "ab")
    # New session => no controlling terminal => survives logout/SSH drop/closing the viewer.
    proc = subprocess.Popen([sys.executable, SELF, "worker", "--run-dir", run_dir, "--serial", serial],
                            stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                            start_new_session=True, close_fds=True)
    return proc.pid


def active_workers(run_dir):
    out = []
    for st in load_states(run_dir):
        if st.get("status") in ("running", "paused") and pid_alive(st.get("pid")):
            out.append(st)
    return out


# --------------------------------------------------------------------------------------
# Notifications (email, ntfy, Pushover, Telegram, Discord, Slack, Home Assistant,
# Uptime Kuma, generic webhook).  Off until [notify] enabled = yes.  A detached
# supervisor process watches state files, so alerts go out even when nobody is attached.
# Workers only enqueue events (and flush high-priority ones once); they never wait on a
# backend the way the tests themselves would.
# --------------------------------------------------------------------------------------

# Keys that must never be written to run.json, logs, the dashboard or error messages.
NOTIFY_SECRET_KEYS = (
    "email_smtp_password", "ntfy_token", "pushover_token", "pushover_user",
    "telegram_bot_token", "discord_webhook", "slack_webhook", "ha_token",
    "ha_webhook", "kuma_push_url", "webhook_url", "smtp_password",
)
# Event -> config toggle (on_<key>).
NOTIFY_EVENTS = {
    "fail": "on_fail", "temp_warn": "on_temp_warn", "temp_pause": "on_temp_pause",
    "temp_abort": "on_temp_abort", "stall": "on_stall", "crash": "on_crash",
    "phase": "on_phase", "pattern": "on_pattern", "finish": "on_finish",
    "digest": "on_digest", "test": None,
}
NOTIFY_TITLES = {
    "fail": "DRIVE FAILED", "temp_warn": "Drive warm", "temp_pause": "Drive paused (hot)",
    "temp_abort": "Drive overheated", "stall": "Drive stalled", "crash": "Worker crashed",
    "phase": "Phase done", "pattern": "Pattern done", "finish": "Burn-in finished",
    "digest": "Burn-in progress", "test": "Notification test",
}
# Events that are rate-limited per drive (or once globally for finish/digest).
NOTIFY_RATE_LIMITED = ("temp_warn", "temp_pause", "stall")
ENV_SECRET = {
    "smtp_password": "BURNIN_SMTP_PASSWORD",
    "email_smtp_password": "BURNIN_SMTP_PASSWORD",
    "email_smtp_user": "BURNIN_SMTP_USER",
    "ntfy_token": "BURNIN_NTFY_TOKEN",
    "pushover_token": "BURNIN_PUSHOVER_TOKEN",
    "pushover_user": "BURNIN_PUSHOVER_USER",
    "telegram_bot_token": "BURNIN_TELEGRAM_BOT_TOKEN",
    "telegram_chat_id": "BURNIN_TELEGRAM_CHAT_ID",
    "discord_webhook": "BURNIN_DISCORD_WEBHOOK",
    "slack_webhook": "BURNIN_SLACK_WEBHOOK",
    "ha_token": "BURNIN_HA_TOKEN",
    "ha_webhook": "BURNIN_HA_WEBHOOK",
    "kuma_push_url": "BURNIN_KUMA_PUSH_URL",
    "webhook_url": "BURNIN_WEBHOOK_URL",
}


def redact(text):
    """Replace tokens, passwords and secret URL path segments so the result is safe to print."""
    if text is None:
        return text
    s = str(text)
    s = re.sub(r"(?i)(token|auth|password|passwd|secret|api[_-]?key|access_token|key)=([^&\s\"']+)",
               r"\1=<redacted>", s)
    s = re.sub(r"(?i)(Authorization:\s*(?:Bearer|Basic)\s+)(\S+)", r"\1<redacted>", s)
    s = re.sub(r"(?i)(api/push/)[^/?\s\"']+", r"\1<redacted>", s)
    s = re.sub(r"(?i)(api/webhook/)[^/?\s\"']+", r"\1<redacted>", s)
    s = re.sub(r"(?i)(bot)[0-9]{6,}:[A-Za-z0-9_-]+", r"\1<redacted>", s)
    s = re.sub(r"(?i)(//[^:@/\s]+:)[^@/\s]+@", r"\1<redacted>@", s)
    s = re.sub(r"(?i)(ntfy\.sh/)[A-Za-z0-9_-]{8,}", r"\1<redacted>", s)
    return s


def _warn_secrets_perms(path):
    try:
        mode = os.stat(path).st_mode
    except OSError:
        return
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        print("burnin: warning: %s is readable by others (mode %03o).  Run: chmod 600 %s"
              % (path, mode & 0o777, path), file=sys.stderr)


def _read_secrets_file(path):
    """INI or KEY=VALUE file.  Returns a lower-case-key dict of non-empty values."""
    out = {}
    if not path or not os.path.isfile(path):
        return out
    _warn_secrets_perms(path)
    cp = configparser.ConfigParser(interpolation=None, inline_comment_prefixes=("#", ";"))
    cp.optionxform = str
    with open(path, "r", encoding="utf-8") as fh:
        raw = fh.read()
    # Accept a bare KEY = value file by wrapping it in a dummy section.
    try:
        cp.read_string("[secrets]\n" + raw if not re.search(r"^\s*\[", raw, re.M) else raw)
    except configparser.Error:
        for line in raw.splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() and v.strip():
                out[k.strip().lower()] = v.strip()
        return out
    for sec in cp.sections():
        for k, v in cp.items(sec):
            if v.strip():
                out[k.strip().lower()] = v.strip()
    return out


def secrets_path(cfg, conf_path=None):
    raw = cfg.s("notify", "secrets") or "notify.secrets"
    if os.path.isabs(raw):
        return raw
    base = os.path.dirname(os.path.abspath(conf_path or default_conf_path()))
    return os.path.join(base, raw)


def load_secrets(cfg, conf_path=None):
    """env vars win, then the secrets file, then (non-recommended) values in burnin.conf."""
    out = {}
    path = secrets_path(cfg, conf_path)
    out.update(_read_secrets_file(path))
    # Password-file keys in the config point at a one-line file.
    for file_key, dest in (("email_smtp_password_file", "smtp_password"),
                           ("ntfy_token_file", "ntfy_token")):
        fp = cfg.s("notify", file_key)
        if not fp:
            continue
        if not os.path.isabs(fp):
            fp = os.path.join(os.path.dirname(path), fp)
        try:
            with open(fp, "r", encoding="utf-8") as fh:
                val = fh.read().strip().splitlines()[0].strip() if os.path.getsize(fp) else ""
            if val:
                out[dest] = val
        except OSError:
            pass
    # Last-resort: a secret typed into burnin.conf itself.
    for k in NOTIFY_SECRET_KEYS + ("telegram_chat_id", "ntfy_url"):
        try:
            val = cfg.s("notify", k)
        except KeyError:
            val = ""
        if val and k not in out:
            out[k.lower()] = val
    for key, env in ENV_SECRET.items():
        if os.environ.get(env):
            out[key] = os.environ[env]
    # Aliases
    if out.get("email_smtp_password") and not out.get("smtp_password"):
        out["smtp_password"] = out["email_smtp_password"]
    return out


def public_config(cfg):
    """A copy of cfg.d safe to write into run.json (secret values stripped)."""
    data = json.loads(json.dumps(cfg.d))  # deep copy of JSON-friendly dict
    n = data.get("notify") or {}
    for k in NOTIFY_SECRET_KEYS:
        if n.get(k):
            n[k] = ""
    return data


def notify_enabled(cfg):
    return cfg.b("notify", "enabled")


def notify_hostname(cfg):
    return cfg.s("notify", "hostname") or os.uname().nodename


def notify_label(cfg):
    return cfg.s("notify", "name") or notify_hostname(cfg)


def event_allowed(cfg, event):
    if event == "test":
        return True
    key = NOTIFY_EVENTS.get(event)
    return bool(key) and cfg.b("notify", key)


def format_event(cfg, event, info=None):
    """Return (title, body, priority) with short phone-readable wording.  priority is
    'high' or 'normal'."""
    info = dict(info or {})
    label = notify_label(cfg)
    host = notify_hostname(cfg)
    serial = info.get("serial") or ""
    headline = NOTIFY_TITLES.get(event, event)
    if serial and event not in ("finish", "digest", "test"):
        title = "%s: %s %s" % (label, headline, serial)
    else:
        title = "%s: %s" % (label, headline)
    lines = []
    if event == "fail":
        lines.append("%s FAILED" % (serial or "drive"))
        if info.get("reasons"):
            lines.append("; ".join(info["reasons"])[:400])
    elif event == "temp_warn":
        lines.append("%s is %sC (warn at %sC)" % (serial, info.get("temp"), info.get("warn_c")))
    elif event == "temp_pause":
        lines.append("%s paused at %sC (resume below %sC)" % (serial, info.get("temp"), info.get("resume_c")))
    elif event == "temp_abort":
        lines.append("%s overheated at %sC (limit %sC)" % (serial, info.get("temp"), info.get("abort_c")))
    elif event == "stall":
        lines.append("%s stalled in phase %s (%s%%) - last update %s ago"
                     % (serial, info.get("phase") or "?", int((info.get("overall") or 0) * 100),
                        fmt_dur(info.get("stale_s"))))
        lines.append("The worker process may have died.  SSH in and run:  ./burnin.sh resume")
    elif event == "crash":
        lines.append("%s worker crashed in phase %s" % (serial, info.get("phase") or "?"))
        if info.get("detail"):
            lines.append(redact(info["detail"])[:300])
        lines.append("SSH in and run:  ./burnin.sh resume")
    elif event == "phase":
        lines.append("%s finished phase %s" % (serial, info.get("phase")))
    elif event == "pattern":
        lines.append("%s finished pattern %s/%s (%s)  errors r/w/c %s"
                     % (serial, info.get("pat_idx"), info.get("pat_total"), info.get("pattern"),
                        info.get("bb") or "0/0/0"))
    elif event == "finish":
        for row in info.get("summary_lines") or []:
            lines.append(row)
        if info.get("report"):
            lines.append("Report: %s" % info["report"])
    elif event == "digest":
        for row in info.get("summary_lines") or []:
            lines.append(row)
    elif event == "test":
        lines.append("If you can read this, alerts from %s are working." % label)
        if info.get("detail"):
            lines.append(info["detail"])
    # Shared footer with the numbers that matter on a phone.
    foot = ["host %s" % host]
    if info.get("size"):
        foot.append(info["size"])
    if info.get("temp") is not None and event not in ("temp_warn", "temp_pause", "temp_abort"):
        foot.append("%sC" % info["temp"])
    if info.get("overall") is not None and event not in ("finish", "digest", "test"):
        foot.append("%d%%" % int(info["overall"] * 100))
    if info.get("eta"):
        foot.append("ETA %s" % info["eta"])
    if event == "test":
        lines.append("host %s" % host)
    elif event not in ("digest",):
        lines.append("  ".join(foot))
    body = "\n".join(l for l in lines if l).strip()
    priority = "high" if event in ("fail", "crash", "stall", "temp_abort") else "normal"
    return title, body, priority


def snapshot_drive(st, now=None):
    """Numbers the message formatter wants, taken from a state.json dict."""
    now = now or time.time()
    eta = None
    if st.get("status") in ("running", "paused") and st.get("eta_total_at"):
        eta = fmt_dur(max(0, st["eta_total_at"] - now))
    bb = st.get("bb") or {}
    return {
        "serial": st.get("serial", ""), "model": st.get("model", ""),
        "size": fmt_size(st.get("size_bytes", 0)), "phase": st.get("phase"),
        "overall": st.get("overall_frac", 0.0), "temp": st.get("temp"),
        "eta": eta, "status": st.get("status"), "verdict": st.get("verdict"),
        "reasons": list(st.get("fail_reasons") or []),
        "bb": "%s/%s/%s" % (bb.get("read", 0), bb.get("write", 0), bb.get("corrupt", 0)),
        "pat_idx": (st.get("pat_idx", 0) or 0) + 1, "pat_total": st.get("pat_total"),
        "pattern": st.get("pattern"),
    }


def run_summary_lines(states, now=None):
    now = now or time.time()
    lines, etas = [], []
    for st in states:
        snap = snapshot_drive(st, now)
        tag = st.get("verdict") or effective_status(st, now).upper()
        bit = "%s  %s  %d%%" % (snap["serial"], tag, int((snap["overall"] or 0) * 100))
        if snap["eta"]:
            bit += "  ETA " + snap["eta"]
            if st.get("eta_total_at"):
                etas.append(st["eta_total_at"] - now)
        if snap["temp"] is not None:
            bit += "  %sC" % snap["temp"]
        if tag == "FAIL" and snap["reasons"]:
            bit += "  - " + snap["reasons"][0]
        lines.append(bit)
    if etas:
        lines.append("ends ~ %s" % fmt_clock(now + max(etas)))
    return lines


# ---- HTTP / SMTP primitives (secrets never go in the returned error text) ---------------
def http_request(url, method="POST", headers=None, body=None, timeout=10):
    """Return (status_code, response_text).  Raises OSError/URLError on network failure.
    `body` is str or bytes; Content-Type defaults to application/json when body looks like JSON."""
    data = None if body is None else (body.encode("utf-8") if isinstance(body, str) else body)
    hdrs = dict(headers or {})
    if data is not None and not any(h.lower() == "content-type" for h in hdrs):
        hdrs["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.getcode(), resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")[:500]


def _smtp_send(cfg, secrets, from_addr, to_addrs, msg, timeout=10):
    host = cfg.s("notify", "email_smtp_host")
    port = cfg.i("notify", "email_smtp_port")
    tls = cfg.s("notify", "email_smtp_tls").lower()
    user = secrets.get("email_smtp_user") or cfg.s("notify", "email_smtp_user")
    password = secrets.get("smtp_password") or secrets.get("email_smtp_password") or ""
    if tls == "ssl":
        smtp = smtplib.SMTP_SSL(host, port, timeout=timeout, context=ssl.create_default_context())
    else:
        smtp = smtplib.SMTP(host, port, timeout=timeout)
    try:
        smtp.ehlo()
        if tls == "starttls":
            smtp.starttls(context=ssl.create_default_context())
            smtp.ehlo()
        if user:
            smtp.login(user, password)
        smtp.sendmail(from_addr, to_addrs, msg.as_string() if hasattr(msg, "as_string") else bytes(msg))
    finally:
        try:
            smtp.quit()
        except Exception:
            pass



# ---- ServerStatus flag hook -------------------------------------------------
# ServerStatus (unreleased) drives a per-node status light from node_monitor.py.
# The only override mechanisms that script currently supports are two flag files
# under /etc/serverstatus:
#   identify     — locate pattern; overrides every other state, including critical
#   maintenance  — maintenance window (checked last, just before the heartbeat)
# There is no fault/critical flag file and no set-state socket or CLI.  This
# hook therefore only creates/clears a maintenance flag while a run is in
# progress (or after a FAIL, if no fault flag is configured, so the light does
# not go back to a healthy heartbeat).  A future fault flag name can be set in
# serverstatus_fault_flag once ServerStatus honours one; until then the setting
# is left empty and no extra file is written.
SS_MARKER = "drive-burnin"
SS_RESERVED_FLAGS = frozenset({"identify"})
SS_OWNED_FILE = "serverstatus-owned.json"
SS_TERMINAL = ("passed", "failed", "aborted")


def _ss_log(log, msg):
    if log:
        try:
            log(msg)
        except Exception:
            pass


def _ss_flag_dir(cfg):
    return cfg.s("notify", "serverstatus_dir") or "/etc/serverstatus"


def _ss_safe_flag_name(name):
    """Return a basename safe to use as a flag, or None if reserved/invalid."""
    name = (name or "").strip()
    if not name or name in (".", "..") or "/" in name or "\\" in name:
        return None
    if name.lower() in SS_RESERVED_FLAGS:
        return None
    return name


def _ss_flag_is_ours(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            head = fh.read(256)
    except OSError:
        return False
    for line in head.splitlines():
        if line.strip():
            return line.strip() == SS_MARKER
    return False


def _ss_owned_path(run_dir):
    return os.path.join(run_dir, SS_OWNED_FILE)


def _ss_load_owned(run_dir):
    data = read_json(_ss_owned_path(run_dir), {}) or {}
    owned = data.get("owned") if isinstance(data, dict) else None
    if not isinstance(owned, list):
        owned = []
    # unique, stable order
    seen = []
    for n in owned:
        if isinstance(n, str) and n not in seen:
            seen.append(n)
    return seen


def _ss_save_owned(run_dir, owned):
    atomic_write_json(_ss_owned_path(run_dir), {"owned": list(owned)})


def _ss_flag_content(run_dir):
    return "%s\nrun=%s\ncreated=%s\n" % (
        SS_MARKER, os.path.basename(os.path.abspath(run_dir)),
        time.strftime("%Y-%m-%dT%H:%M:%S"))


def _ss_desired_flags(states, now, have_fault):
    """Return (want_maintenance, want_fault) for the current drive states."""
    if not states:
        return False, False
    any_fail = any(
        (s.get("verdict") or "") == "FAIL" or effective_status(s, now) == "failed"
        for s in states)
    any_active = any(effective_status(s, now) not in SS_TERMINAL for s in states)
    if any_active:
        return True, bool(any_fail and have_fault)
    if any_fail:
        # Prefer a real fault indication when ServerStatus supports one; otherwise
        # keep maintenance so the light does not return to a healthy heartbeat.
        if have_fault:
            return False, True
        return True, False
    return False, False


def probe_serverstatus(cfg):
    """Used by notify-test: confirm the flag directory without changing states.

    Missing directory is a quiet skip (ServerStatus is not installed), not an
    error.  A present directory is probed with a short-lived writetest file.
    Never touches the identify flag or a configured state flag.
    """
    d = _ss_flag_dir(cfg)
    if not os.path.isdir(d):
        return "skipped (no flag dir at %s; ServerStatus not installed)" % d
    probe = os.path.join(d, ".drive-burnin-writetest")
    # Never collide with a reserved or configured flag name.
    if os.path.basename(probe).lower() in SS_RESERVED_FLAGS:
        raise RuntimeError("internal error: probe name is reserved")
    try:
        with open(probe, "w", encoding="utf-8") as fh:
            fh.write(SS_MARKER + "\nprobe\n")
        os.unlink(probe)
    except OSError as exc:
        # Best effort cleanup
        try:
            if os.path.exists(probe):
                os.unlink(probe)
        except OSError:
            pass
        raise RuntimeError("flag directory not writable: %s (%s)" % (d, exc))
    maint = _ss_safe_flag_name(cfg.s("notify", "serverstatus_maintenance_flag") or "maintenance")
    fault = _ss_safe_flag_name(cfg.s("notify", "serverstatus_fault_flag"))
    bits = ["flag directory writable"]
    if maint:
        bits.append("maintenance flag=%s" % maint)
    else:
        bits.append("maintenance flag not usable (reserved or empty)")
    if fault:
        bits.append("fault flag=%s" % fault)
    else:
        bits.append("no fault flag configured (current ServerStatus has none)")
    return "; ".join(bits)


def sync_serverstatus(cfg, run_dir, states, now=None, log=None, memo=None):
    """Create or remove the flag files this run owns, to match `states`.

    No-op (and never raises) when the hook is disabled or the flag directory
    is missing.  Only unlinks files this tool created (marker + owned list).
    The identify flag is never created or removed.
    Returns a short status string.
    """
    now = now if now is not None else time.time()
    memo = memo if memo is not None else {}
    if not cfg.b("notify", "serverstatus"):
        return "disabled"
    d = _ss_flag_dir(cfg)
    if not os.path.isdir(d):
        if not memo.get("skip_logged"):
            _ss_log(log, "serverstatus: flag dir missing at %s, skipping" % d)
            memo["skip_logged"] = True
        memo["last"] = "skipped (no flag dir)"
        return memo["last"]

    maint_name = _ss_safe_flag_name(cfg.s("notify", "serverstatus_maintenance_flag") or "maintenance")
    raw_fault = (cfg.s("notify", "serverstatus_fault_flag") or "").strip()
    if raw_fault and _ss_safe_flag_name(raw_fault) is None:
        if not memo.get("bad_fault_logged"):
            _ss_log(log, "serverstatus: refusing fault flag name %r (reserved or invalid)" % raw_fault)
            memo["bad_fault_logged"] = True
    if (cfg.s("notify", "serverstatus_maintenance_flag") or "maintenance").strip() and maint_name is None:
        if not memo.get("bad_maint_logged"):
            _ss_log(log, "serverstatus: refusing maintenance flag name (reserved or invalid); hook idle")
            memo["bad_maint_logged"] = True
        memo["last"] = "idle (invalid flag name)"
        return memo["last"]
    fault_name = _ss_safe_flag_name(raw_fault)

    want_maint, want_fault = _ss_desired_flags(states, now, have_fault=bool(fault_name))
    desired = {}
    if maint_name:
        desired[maint_name] = want_maint
    if fault_name:
        desired[fault_name] = want_fault

    owned = _ss_load_owned(run_dir)
    # Union configured names with previously owned names so a config change still
    # lets us clear a flag we created earlier.
    candidates = []
    for n in list(desired.keys()) + list(owned):
        if n not in candidates:
            candidates.append(n)

    new_owned = list(owned)
    actions = []

    def ensure_set(name):
        path = os.path.join(d, name)
        if os.path.basename(path).lower() in SS_RESERVED_FLAGS:
            return
        if os.path.exists(path):
            if _ss_flag_is_ours(path):
                if name not in new_owned:
                    new_owned.append(name)
                return
            # Someone else already raised this flag; leave it, do not own it.
            if not memo.get("foreign_%s" % name):
                _ss_log(log, "serverstatus: %s already present and not ours, leaving it" % name)
                memo["foreign_%s" % name] = True
            return
        try:
            atomic_write_text(path, _ss_flag_content(run_dir))
        except OSError as exc:
            _ss_log(log, "serverstatus: could not create %s: %s" % (name, exc))
            return
        if name not in new_owned:
            new_owned.append(name)
        actions.append("set %s" % name)
        _ss_log(log, "serverstatus: set %s" % path)

    def ensure_clear(name):
        path = os.path.join(d, name)
        if os.path.basename(path).lower() in SS_RESERVED_FLAGS:
            if name in new_owned:
                new_owned.remove(name)
            return
        if not os.path.exists(path):
            if name in new_owned:
                new_owned.remove(name)
            return
        if not _ss_flag_is_ours(path):
            # Do not remove a flag we did not create (or that was replaced).
            if name in new_owned:
                new_owned.remove(name)
            return
        try:
            os.unlink(path)
        except OSError as exc:
            _ss_log(log, "serverstatus: could not remove %s: %s" % (name, exc))
            return
        if name in new_owned:
            new_owned.remove(name)
        actions.append("cleared %s" % name)
        _ss_log(log, "serverstatus: cleared %s" % path)

    for name in candidates:
        if name.lower() in SS_RESERVED_FLAGS:
            if name in new_owned:
                new_owned.remove(name)
            continue
        if not _ss_safe_flag_name(name):
            continue
        want = desired.get(name, False)
        if want:
            ensure_set(name)
        else:
            ensure_clear(name)

    # Never leave identify in the owned list, and never touch it on disk.
    new_owned = [n for n in new_owned if n.lower() not in SS_RESERVED_FLAGS]
    if new_owned != owned:
        try:
            _ss_save_owned(run_dir, new_owned)
        except OSError as exc:
            _ss_log(log, "serverstatus: could not record owned flags: %s" % exc)
    summary = ", ".join(actions) if actions else (
        "held %s" % (", ".join(new_owned) if new_owned else "none"))
    memo["last"] = summary
    memo["owned"] = list(new_owned)
    return summary


# ---- Backends ----------------------------------------------------------------------------
def list_backends(cfg, secrets):
    """Return backend ids that have enough configuration to attempt a send.
    ha_webhook and ha_service are separate if both are set.  email uses sendmail if
    email_sendmail is set, otherwise SMTP."""
    out = []
    if cfg.b("notify", "email") and cfg.s("notify", "email_to"):
        if cfg.s("notify", "email_sendmail"):
            out.append("sendmail")
        elif cfg.s("notify", "email_smtp_host"):
            out.append("email")
    if cfg.b("notify", "ntfy") and (secrets.get("ntfy_url") or cfg.s("notify", "ntfy_url")):
        out.append("ntfy")
    if cfg.b("notify", "pushover") and secrets.get("pushover_token") and secrets.get("pushover_user"):
        out.append("pushover")
    if cfg.b("notify", "telegram") and secrets.get("telegram_bot_token") and (
            secrets.get("telegram_chat_id") or cfg.s("notify", "telegram_chat_id")):
        out.append("telegram")
    if cfg.b("notify", "discord") and secrets.get("discord_webhook"):
        out.append("discord")
    if cfg.b("notify", "slack") and secrets.get("slack_webhook"):
        out.append("slack")
    if cfg.b("notify", "ha"):
        if secrets.get("ha_webhook"):
            out.append("ha_webhook")
        if cfg.s("notify", "ha_url") and secrets.get("ha_token"):
            out.append("ha_service")
    if cfg.b("notify", "kuma") and secrets.get("kuma_push_url"):
        out.append("kuma")
    if cfg.b("notify", "webhook") and secrets.get("webhook_url"):
        out.append("webhook")
    if cfg.b("notify", "serverstatus"):
        out.append("serverstatus")
    return out


def send_backend(cfg, secrets, backend, event, title, body, priority, attach=None, extra=None, timeout=None):
    """Send one message.  Returns a short success string or raises Exception (already redacted).
    Kuma uses `extra['kuma_status']` ('up'/'down'); defaults to down for fail/stall/crash."""
    timeout = timeout if timeout is not None else max(3.0, cfg.f("notify", "http_timeout_s"))
    extra = extra or {}
    try:
        if backend == "email":
            return _send_email(cfg, secrets, title, body, attach, timeout, use_sendmail=False)
        if backend == "sendmail":
            return _send_email(cfg, secrets, title, body, attach, timeout, use_sendmail=True)
        if backend == "ntfy":
            return _send_ntfy(cfg, secrets, title, body, priority, timeout)
        if backend == "pushover":
            return _send_pushover(cfg, secrets, title, body, priority, timeout)
        if backend == "telegram":
            return _send_telegram(cfg, secrets, title, body, timeout)
        if backend == "discord":
            return _send_discord(cfg, secrets, title, body, timeout)
        if backend == "slack":
            return _send_slack(cfg, secrets, title, body, timeout)
        if backend == "ha_webhook":
            return _send_ha_webhook(cfg, secrets, event, title, body, extra, timeout)
        if backend == "ha_service":
            return _send_ha_service(cfg, secrets, title, body, timeout)
        if backend == "kuma":
            status = extra.get("kuma_status") or (
                "down" if event in ("fail", "stall", "crash", "temp_abort") else "up")
            return _send_kuma(cfg, secrets, status, (title + " - " + body.split("\n")[0])[:180], timeout)
        if backend == "webhook":
            return _send_webhook(cfg, secrets, event, title, body, priority, extra, timeout)
        if backend == "serverstatus":
            return probe_serverstatus(cfg)
        raise RuntimeError("unknown backend %s" % backend)
    except Exception as exc:
        raise type(exc)(redact(str(exc))) from None


def _send_email(cfg, secrets, title, body, attach, timeout, use_sendmail):
    to_raw = cfg.s("notify", "email_to")
    to_addrs = [a.strip() for a in re.split(r"[,\s;]+", to_raw) if a.strip()]
    if not to_addrs:
        raise RuntimeError("email_to is empty")
    from_addr = cfg.s("notify", "email_from") or to_addrs[0]
    prefix = cfg.s("notify", "email_subject_prefix")
    msg = email.message.EmailMessage()
    msg["From"] = from_addr
    msg["To"] = ", ".join(to_addrs)
    msg["Subject"] = (prefix + " " if prefix else "") + title
    msg["Date"] = email.utils.formatdate(localtime=True)
    msg["Message-ID"] = email.utils.make_msgid(domain=from_addr.split("@")[-1])
    msg.set_content(body)
    if attach and os.path.isfile(attach):
        with open(attach, "rb") as fh:
            data = fh.read()
        msg.add_attachment(data, maintype="text", subtype="plain",
                           filename=os.path.basename(attach))
    if use_sendmail:
        sendmail = cfg.s("notify", "email_sendmail") or "sendmail"
        argv = shlex.split(sendmail) + ["-t", "-i"]
        proc = subprocess.run(argv, input=msg.as_bytes(), stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, timeout=timeout)
        if proc.returncode != 0:
            raise RuntimeError("sendmail exited %d: %s" % (proc.returncode, redact(proc.stdout.decode("utf-8", "replace")[-200:])))
        return "sendmail accepted"
    host, port = cfg.s("notify", "email_smtp_host"), cfg.i("notify", "email_smtp_port")
    _smtp_send(cfg, secrets, from_addr, to_addrs, msg, timeout=timeout)
    return "SMTP %s:%s accepted" % (host, port)


def _send_ntfy(cfg, secrets, title, body, priority, timeout):
    url = secrets.get("ntfy_url") or cfg.s("notify", "ntfy_url")
    hdrs = {"Title": title, "Priority": "5" if priority == "high" else "3",
            "Tags": "warning" if priority == "high" else "white_check_mark"}
    tok = secrets.get("ntfy_token")
    if tok:
        hdrs["Authorization"] = "Bearer " + tok
    code, text = http_request(url, "POST", headers=hdrs, body=body, timeout=timeout)
    if code >= 300:
        raise RuntimeError("ntfy HTTP %s: %s" % (code, redact(text)[:200]))
    return "HTTP %s %s" % (code, redact(url))


def _send_pushover(cfg, secrets, title, body, priority, timeout):
    url = cfg.s("notify", "pushover_url") or "https://api.pushover.net/1/messages.json"
    payload = urllib.parse.urlencode({
        "token": secrets["pushover_token"], "user": secrets["pushover_user"],
        "title": title, "message": body[:1024],
        "priority": "1" if priority == "high" else "0",
    }).encode("utf-8")
    code, text = http_request(url, "POST",
                              headers={"Content-Type": "application/x-www-form-urlencoded"},
                              body=payload, timeout=timeout)
    if code >= 300:
        raise RuntimeError("pushover HTTP %s: %s" % (code, redact(text)[:200]))
    return "HTTP %s" % code


def _send_telegram(cfg, secrets, title, body, timeout):
    token = secrets["telegram_bot_token"]
    chat = secrets.get("telegram_chat_id") or cfg.s("notify", "telegram_chat_id")
    api = cfg.s("notify", "telegram_api").rstrip("/")
    url = "%s/bot%s/sendMessage" % (api, token)
    payload = json.dumps({"chat_id": chat, "text": title + "\n" + body})
    code, text = http_request(url, "POST", body=payload, timeout=timeout)
    if code >= 300:
        raise RuntimeError("telegram HTTP %s: %s" % (code, redact(text)[:200]))
    return "HTTP %s" % code


def _send_discord(cfg, secrets, title, body, timeout):
    payload = json.dumps({"content": (title + "\n" + body)[:2000]})
    code, text = http_request(secrets["discord_webhook"], "POST", body=payload, timeout=timeout)
    if code >= 300:
        raise RuntimeError("discord HTTP %s: %s" % (code, redact(text)[:200]))
    return "HTTP %s" % code


def _send_slack(cfg, secrets, title, body, timeout):
    payload = json.dumps({"text": title + "\n" + body})
    code, text = http_request(secrets["slack_webhook"], "POST", body=payload, timeout=timeout)
    if code >= 300:
        raise RuntimeError("slack HTTP %s: %s" % (code, redact(text)[:200]))
    return "HTTP %s" % code


def _event_payload(cfg, event, title, body, priority, extra):
    return {"event": event, "title": title, "body": body, "priority": priority,
            "name": notify_label(cfg), "hostname": notify_hostname(cfg),
            **{k: v for k, v in (extra or {}).items() if k in
               ("serial", "phase", "overall", "temp", "verdict")}}


def _send_ha_webhook(cfg, secrets, event, title, body, extra, timeout):
    payload = json.dumps(_event_payload(cfg, event, title, body, extra.get("priority", "normal"), extra))
    code, text = http_request(secrets["ha_webhook"], "POST", body=payload, timeout=timeout)
    if code >= 300:
        raise RuntimeError("ha webhook HTTP %s: %s" % (code, redact(text)[:200]))
    return "HTTP %s" % code


def _send_ha_service(cfg, secrets, title, body, timeout):
    base = cfg.s("notify", "ha_url").rstrip("/")
    service = cfg.s("notify", "ha_service") or "notify.notify"
    domain, _, name = service.partition(".")
    url = "%s/api/services/%s/%s" % (base, domain, name or "notify")
    hdrs = {"Authorization": "Bearer " + secrets["ha_token"]}
    payload = json.dumps({"title": title, "message": body})
    code, text = http_request(url, "POST", headers=hdrs, body=payload, timeout=timeout)
    if code >= 300:
        raise RuntimeError("ha service HTTP %s: %s" % (code, redact(text)[:200]))
    return "HTTP %s" % code


def _send_kuma(cfg, secrets, status, msg, timeout):
    url = secrets["kuma_push_url"]
    parts = list(urllib.parse.urlparse(url))
    q = dict(urllib.parse.parse_qsl(parts[4], keep_blank_values=True))
    q["status"] = status
    q["msg"] = msg[:200]
    parts[4] = urllib.parse.urlencode(q)
    code, text = http_request(urllib.parse.urlunparse(parts), "GET", timeout=timeout)
    if code >= 300:
        raise RuntimeError("kuma HTTP %s: %s" % (code, redact(text)[:200]))
    return "HTTP %s status=%s" % (code, status)


def _send_webhook(cfg, secrets, event, title, body, priority, extra, timeout):
    payload = json.dumps(_event_payload(cfg, event, title, body, priority, extra))
    hdrs = {}
    raw = cfg.s("notify", "webhook_header")
    if raw and ":" in raw:
        k, v = raw.split(":", 1)
        hdrs[k.strip()] = v.strip()
    code, text = http_request(secrets["webhook_url"], "POST", headers=hdrs, body=payload, timeout=timeout)
    if code >= 300:
        raise RuntimeError("webhook HTTP %s: %s" % (code, redact(text)[:200]))
    return "HTTP %s" % code


# ---- Queue, rate-limit, emit -------------------------------------------------------------
class Notifier:
    """Disk-backed outgoing queue + rate limiter.  Safe to construct in any process."""

    def __init__(self, cfg, run_dir, conf_path=None, now=None):
        self.cfg = cfg
        self.run_dir = run_dir
        self.conf_path = conf_path or (read_json(os.path.join(run_dir, "run.json"), {}) or {}).get("conf_path")
        self.now = now or time.time
        self.qdir = os.path.join(run_dir, "notify-queue") if run_dir else None
        self.rate_path = os.path.join(run_dir, "notify-rate.json") if run_dir else None
        self.log_path = os.path.join(run_dir, "notify.log") if run_dir else None
        if self.qdir:
            os.makedirs(self.qdir, exist_ok=True)

    def secrets(self):
        return load_secrets(self.cfg, self.conf_path)

    def nlog(self, msg):
        line = "%s  %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), redact(msg))
        if self.log_path:
            try:
                with open(self.log_path, "a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
            except OSError:
                pass

    def _rate(self):
        return read_json(self.rate_path, {}) or {}

    def _save_rate(self, data):
        if self.rate_path:
            atomic_write_json(self.rate_path, data)

    def rate_ok(self, event, serial=""):
        if event not in NOTIFY_RATE_LIMITED:
            return True
        key = "%s:%s" % (event, serial or "*")
        data = self._rate() or {}
        if key not in data:
            return True
        return self.now() - float(data[key]) >= self.cfg.f("notify", "rate_limit_minutes") * 60

    def rate_touch(self, event, serial=""):
        if event not in NOTIFY_RATE_LIMITED:
            return
        data = self._rate()
        data["%s:%s" % (event, serial or "*")] = self.now()
        self._save_rate(data)

    def clear_rate(self, event, serial=""):
        data = self._rate()
        data.pop("%s:%s" % (event, serial or "*"), None)
        self._save_rate(data)

    def _next_id(self):
        n = int((self._rate() or {}).get("_seq") or 0) + 1
        data = self._rate()
        data["_seq"] = n
        self._save_rate(data)
        return n

    def enqueue(self, backend, event, title, body, priority, attach=None, extra=None):
        item = {"id": self._next_id(), "backend": backend, "event": event, "title": title,
                "body": body, "priority": priority, "attach": attach, "extra": extra or {},
                "created": self.now(), "tries": 0, "next_try": self.now()}
        path = os.path.join(self.qdir, "%06d-%s.json" % (item["id"], backend))
        atomic_write_json(path, item)
        return path

    def queued(self):
        if not self.qdir or not os.path.isdir(self.qdir):
            return []
        out = []
        for name in sorted(os.listdir(self.qdir)):
            if not name.endswith(".json"):
                continue
            item = read_json(os.path.join(self.qdir, name))
            if item:
                item["_path"] = os.path.join(self.qdir, name)
                out.append(item)
        return out

    def emit(self, event, info=None, attach=None, extra=None, flush=None):
        """Build a message, enqueue it for every configured backend, optionally flush.
        Returns the number of queue items created (0 if disabled / rate-limited / no backends).
        Never raises."""
        try:
            if event != "test" and not notify_enabled(self.cfg):
                return 0
            if not event_allowed(self.cfg, event):
                return 0
            info = dict(info or {})
            if not self.rate_ok(event, info.get("serial") or ""):
                return 0
            title, body, priority = format_event(self.cfg, event, info)
            secrets = self.secrets()
            backends = list_backends(self.cfg, secrets)
            if not backends:
                return 0
            extra = dict(extra or {})
            extra.setdefault("serial", info.get("serial"))
            extra.setdefault("phase", info.get("phase"))
            extra.setdefault("overall", info.get("overall"))
            extra.setdefault("temp", info.get("temp"))
            extra.setdefault("verdict", info.get("verdict"))
            extra.setdefault("priority", priority)
            n = 0
            for b in backends:
                self.enqueue(b, event, title, body, priority, attach=attach, extra=extra)
                n += 1
            self.rate_touch(event, info.get("serial") or "")
            self.nlog("%s -> %s: %s" % (event, ",".join(backends), title))
            do_flush = (priority == "high") if flush is None else flush
            if do_flush:
                self.flush()
            return n
        except Exception as exc:
            self.nlog("emit %s failed: %s" % (event, redact(exc)))
            return 0

    def flush(self, force=False):
        """Attempt every due queue item once.  Failed sends stay on disk with backoff.
        One backend failing never prevents the others from being tried.  Returns
        (sent, remaining, errors)."""
        secrets = self.secrets()
        sent = rem = 0
        errors = []
        now = self.now()
        for item in self.queued():
            if not force and item.get("next_try", 0) > now:
                rem += 1
                continue
            try:
                msg = send_backend(self.cfg, secrets, item["backend"], item["event"],
                                   item["title"], item["body"], item["priority"],
                                   attach=item.get("attach"), extra=item.get("extra") or {})
                self.nlog("sent %s/%s: %s" % (item["backend"], item["event"], msg))
                try:
                    os.remove(item["_path"])
                except OSError:
                    pass
                sent += 1
            except Exception as exc:
                item["tries"] = int(item.get("tries") or 0) + 1
                delay = min(3600, 15 * (2 ** min(8, item["tries"] - 1)))
                item["next_try"] = now + delay
                item["last_error"] = redact(str(exc))[:300]
                atomic_write_json(item["_path"], {k: v for k, v in item.items() if k != "_path"})
                self.nlog("retry %s/%s in %ss (try %d): %s" % (item["backend"], item["event"], delay,
                                                              item["tries"], item["last_error"]))
                rem += 1
                errors.append((item["backend"], item["last_error"]))
        return sent, rem, errors


def emit_notify(cfg, run_dir, event, info=None, attach=None, extra=None, flush=None):
    """Safe wrapper used by workers and the supervisor.  Swallows every error."""
    try:
        if not run_dir:
            return 0
        conf_path = (read_json(os.path.join(run_dir, "run.json"), {}) or {}).get("conf_path")
        # Prefer the live conf (so mid-run edits to [notify] / secrets take effect).
        live = cfg
        if conf_path and os.path.isfile(conf_path):
            try:
                live = load_config(conf_path)
            except Exception:
                live = cfg
        return Notifier(live, run_dir, conf_path=conf_path).emit(event, info=info, attach=attach,
                                                                extra=extra, flush=flush)
    except Exception:
        return 0


# ---- Supervisor (detached process) -------------------------------------------------------
class NotifierProc:
    """Watches a run directory: stall / crash / finish / daily digest / Kuma heartbeat,
    ServerStatus flag sync, and the retry queue.  Started by `start` / `resume`;
    `q` on the dashboard does not affect it."""

    def __init__(self, run_dir):
        self.run_dir = run_dir
        self.runinfo = read_json(os.path.join(run_dir, "run.json"), {}) or {}
        self.conf_path = self.runinfo.get("conf_path")
        self.cfg = load_config(self.conf_path) if self.conf_path and os.path.isfile(self.conf_path) \
            else Cfg(self.runinfo.get("config") or {})
        self.n = Notifier(self.cfg, run_dir, conf_path=self.conf_path)
        self.state_path = os.path.join(run_dir, "notifier-state.json")
        self.st = read_json(self.state_path, {}) or {}
        self.stop = False
        self.lock_fd = None

    def save(self):
        self.st["pid"] = os.getpid()
        self.st["t_updated"] = time.time()
        atomic_write_json(self.state_path, self.st)

    def on_signal(self, signum, frame):
        self.stop = True

    def acquire(self):
        self.lock_fd = open(os.path.join(self.run_dir, "notifier.lock"), "w")
        try:
            fcntl.flock(self.lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            die("a notifier is already running for %s" % self.run_dir)

    def tick(self, now=None):
        """One supervisor pass.  Returns True if the run is fully finished and the queue is empty
        (the process may exit).  Reloads [notify] from the live conf each time."""
        if self.conf_path and os.path.isfile(self.conf_path):
            try:
                self.cfg = load_config(self.conf_path)
                self.n.cfg = self.cfg
            except Exception:
                pass
        now = now if now is not None else time.time()
        states = load_states(self.run_dir, self.runinfo)
        self._detect_stalls(states, now)
        self._detect_crashes(states, now)
        self._maybe_digest(states, now)
        self._maybe_finish(states, now)
        self._kuma_heartbeat(states, now)
        self._sync_serverstatus(states, now)
        self.n.flush()
        self.save()
        finished = states and all(effective_status(s, now) in FINAL_STATUSES for s in states)
        return bool(finished and self.st.get("finish_sent") and not self.n.queued())

    def _detect_stalls(self, states, now):
        if not event_allowed(self.cfg, "stall"):
            return
        limit = self.cfg.f("notify", "stall_minutes") * 60
        sent = self.st.setdefault("stalls", {})
        for st in states:
            serial = st.get("serial")
            eff = effective_status(st, now)
            if eff in FINAL_STATUSES or eff in ("aborted", "queued"):
                sent.pop(serial, None)
                self.n.clear_rate("stall", serial)
                continue
            stale = now - float(st.get("t_updated") or 0)
            is_stale = (eff == "stalled") or (eff in ("running", "paused") and stale >= limit)
            if not is_stale:
                sent.pop(serial, None)
                continue
            if sent.get(serial):
                continue
            info = snapshot_drive(st, now)
            info["stale_s"] = stale
            if emit_notify(self.cfg, self.run_dir, "stall", info=info):
                sent[serial] = now

    def _detect_crashes(self, states, now):
        if not event_allowed(self.cfg, "crash"):
            return
        sent = self.st.setdefault("crashes", {})
        for st in states:
            serial = st.get("serial")
            if st.get("status") == "error":
                if sent.get(serial):
                    continue
                info = snapshot_drive(st, now)
                info["detail"] = (st.get("last_event") or "")[:300]
                if emit_notify(self.cfg, self.run_dir, "crash", info=info):
                    sent[serial] = now
            else:
                sent.pop(serial, None)

    def _maybe_digest(self, states, now):
        if not event_allowed(self.cfg, "digest") or not states:
            return
        mode = self.cfg.s("notify", "digest").lower()
        if mode in ("no", "off", "none", ""):
            return
        due = self.st.get("next_digest")
        if due is None:
            self.st["next_digest"] = self._next_digest(now, first=True)
            return
        if now < due:
            return
        info = {"summary_lines": run_summary_lines(states, now)}
        emit_notify(self.cfg, self.run_dir, "digest", info=info, flush=True)
        self.st["next_digest"] = self._next_digest(now, first=False)
        self.st["last_digest"] = now

    def _next_digest(self, now, first):
        mode = self.cfg.s("notify", "digest").lower()
        if mode == "every":
            step = max(60.0, self.cfg.f("notify", "digest_every_h") * 3600)
            return now + step
        # daily at digest_at (local time).  Skip a 'first' fire if that time today already passed?
        # First scheduled fire is the next occurrence (don't dump a digest the moment the run starts).
        raw = self.cfg.s("notify", "digest_at") or "08:00"
        try:
            hh, mm = [int(x) for x in raw.split(":")[:2]]
        except ValueError:
            hh, mm = 8, 0
        loc = time.localtime(now)
        target = time.mktime((loc.tm_year, loc.tm_mon, loc.tm_mday, hh, mm, 0, 0, 0, -1))
        if target <= now:
            target += 86400
        return target

    def _maybe_finish(self, states, now):
        if self.st.get("finish_sent") or not states:
            return
        if not all(effective_status(s, now) in FINAL_STATUSES for s in states):
            return
        try:
            build_reports(self.run_dir)
        except Exception as exc:
            self.n.nlog("report at finish failed: %s" % redact(exc))
        report = os.path.join(self.run_dir, "report.txt")
        info = {"summary_lines": run_summary_lines(states, now),
                "report": report if os.path.isfile(report) else ""}
        emit_notify(self.cfg, self.run_dir, "finish", info=info,
                    attach=report if os.path.isfile(report) else None, flush=True)
        self.st["finish_sent"] = now
        # Final Kuma state for the finished run.
        if any((s.get("verdict") or "") == "FAIL" for s in states):
            self._push_kuma("down", "burn-in finished with failures", now, force=True)
        else:
            self._push_kuma("up", "burn-in finished: all passed", now, force=True)

    def _kuma_heartbeat(self, states, now):
        if not self.cfg.b("notify", "kuma"):
            return
        interval = max(1.0, self.cfg.f("notify", "kuma_heartbeat_minutes") * 60)
        last = self.st.get("kuma_last") or 0
        if now - last < interval and not self.st.get("finish_sent"):
            return
        if any(effective_status(s, now) in ("stalled", "error") or s.get("verdict") == "FAIL"
               for s in states):
            self._push_kuma("down", "drive failed or stalled", now)
        else:
            self._push_kuma("up", "burn-in running" if any(
                effective_status(s, now) in ("running", "paused") for s in states) else "idle", now)

    def _sync_serverstatus(self, states, now):
        memo = self.st.setdefault("serverstatus", {})
        try:
            sync_serverstatus(self.cfg, self.run_dir, states, now=now,
                              log=self.n.nlog, memo=memo)
        except Exception as exc:
            self.n.nlog("serverstatus sync failed: %s" % redact(exc))

    def _push_kuma(self, status, msg, now, force=False):
        secrets = self.n.secrets()
        if not secrets.get("kuma_push_url"):
            return
        try:
            send_backend(self.cfg, secrets, "kuma", "digest", notify_label(self.cfg), msg, "normal",
                         extra={"kuma_status": status})
            self.n.nlog("kuma heartbeat status=%s %s" % (status, msg))
            self.st["kuma_last"] = now
            self.st["kuma_status"] = status
        except Exception as exc:
            self.n.nlog("kuma heartbeat failed: %s" % redact(exc))

    def run(self):
        self.acquire()
        signal.signal(signal.SIGTERM, self.on_signal)
        signal.signal(signal.SIGINT, self.on_signal)
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        self.n.nlog("notifier pid %d started" % os.getpid())
        self.save()
        try:
            while not self.stop:
                try:
                    if self.tick():
                        # Stay briefly so a late queue retry can still go out, then exit.
                        time.sleep(min(5.0, max(1.0, self.cfg.f("notify", "poll_s"))))
                        self.n.flush()
                        break
                except Exception as exc:
                    self.n.nlog("tick error: %s" % redact(exc))
                # Sleep in short slices so SIGTERM is noticed quickly.
                end = time.monotonic() + max(1.0, self.cfg.f("notify", "poll_s"))
                while time.monotonic() < end and not self.stop:
                    time.sleep(0.4)
        finally:
            try:
                states = load_states(self.run_dir, self.runinfo)
                self._sync_serverstatus(states, time.time())
            except Exception as exc:
                try:
                    self.n.nlog("serverstatus final sync failed: %s" % redact(exc))
                except Exception:
                    pass
            try:
                self.n.flush()
            except Exception:
                pass
            self.n.nlog("notifier pid %d exiting" % os.getpid())
            self.save()


def notifier_alive(run_dir):
    st = read_json(os.path.join(run_dir, "notifier-state.json"), {}) or {}
    return pid_alive(st.get("pid"))


def spawn_notifier(run_dir):
    os.makedirs(run_dir, exist_ok=True)
    out = open(os.path.join(run_dir, "notifier.out"), "ab")
    proc = subprocess.Popen([sys.executable, SELF, "notifier", "--run-dir", run_dir],
                            stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                            start_new_session=True, close_fds=True)
    return proc.pid


def maybe_spawn_notifier(cfg, run_dir):
    """Start the supervisor when alerts, Kuma, or the ServerStatus hook is on.  Idempotent."""
    if not notify_enabled(cfg) and not cfg.b("notify", "kuma") and not cfg.b("notify", "serverstatus"):
        return None
    if not list_backends(cfg, load_secrets(cfg)):
        # Still start it if enabled: Joe may add secrets mid-run; stall detection is free.
        if not notify_enabled(cfg):
            return None
    if notifier_alive(run_dir):
        return None
    pid = spawn_notifier(run_dir)
    print("started notifier (pid %d)" % pid)
    return pid


def stop_notifier(run_dir, wait=10):
    st = read_json(os.path.join(run_dir, "notifier-state.json"), {}) or {}
    pid = st.get("pid")
    if pid and pid_alive(pid):
        try:
            os.kill(int(pid), signal.SIGTERM)
        except OSError:
            return
        deadline = time.time() + wait
        while time.time() < deadline and pid_alive(pid):
            time.sleep(0.2)


def cmd_notify_test(args, cfg):
    """Send a test (or preview) message to every configured backend and print the result."""
    event = args.event or "test"
    if event not in NOTIFY_EVENTS:
        die("unknown event %s (one of: %s)" % (event, ", ".join(sorted(NOTIFY_EVENTS))))
    secrets = load_secrets(cfg)
    backends = list_backends(cfg, secrets)
    label, host = notify_label(cfg), notify_hostname(cfg)
    print("Testing notifications for \"%s\" (host %s)" % (label, host))
    if not notify_enabled(cfg):
        print("Note: [notify] enabled = no, so a real run would not send alerts.  Testing anyway.")
    if not backends:
        print("No backends are configured.  See the [notify] section in burnin.conf")
        print("(the easiest start is ntfy or email).  Then re-run:  ./burnin.sh notify-test")
        return 1
    info = {"serial": "EXAMPLE123", "phase": "badblocks", "overall": 0.42, "temp": 41,
            "size": "16.0 TB", "eta": "4d08h", "warn_c": cfg.i("temperature", "warn_c"),
            "abort_c": cfg.i("temperature", "abort_c"), "resume_c": cfg.i("temperature", "resume_c"),
            "reasons": ["Reallocated_Sector_Ct increased by 8 (allowed 0)"],
            "bb": "0/0/0", "pat_idx": 2, "pat_total": 4, "pattern": "0x55",
            "summary_lines": ["EXAMPLE123  FAIL  42%  - Reallocated_Sector_Ct increased by 8 (allowed 0)",
                              "EXAMPLE456  RUNNING  67%  ETA 3d12h  38C"],
            "report": "/var/log/drive-burnin/run-.../report.txt",
            "detail": "This is a --event %s preview." % event if event != "test" else ""}
    title, body, priority = format_event(cfg, event, info)
    print("")
    print("  Title:    %s" % title)
    print("  Priority: %s" % priority)
    print("  Body:")
    for line in body.splitlines():
        print("    " + line)
    print("")
    ok = fail = 0
    width = max(len(b) for b in backends)
    for b in backends:
        extra = {"kuma_status": "down" if event in ("fail", "stall", "crash", "temp_abort") else "up",
                 "serial": info["serial"], "priority": priority}
        try:
            msg = send_backend(cfg, secrets, b, event, title, body, priority, extra=extra)
            print("  %-*s  OK    %s" % (width, b, redact(msg)))
            ok += 1
        except Exception as exc:
            print("  %-*s  FAIL  %s" % (width, b, redact(exc)))
            fail += 1
    print("")
    print("%d backend(s) OK, %d failed." % (ok, fail))
    return 0 if fail == 0 else 1


def cmd_notifier(args, cfg):
    run_dir = args.run_dir or args.run or latest_run(log_dir_of(cfg))
    if not run_dir:
        die("no run found")
    NotifierProc(run_dir).run()
    return 0




# --------------------------------------------------------------------------------------
# Commands: list / start / resume / abort
# --------------------------------------------------------------------------------------
def cmd_list(args, cfg):
    js, ctx = get_lsblk(), system_context()
    for n in list_disks(js):
        ins = inspect_disk(n["path"], js, ctx)
        if ins["hard"]:
            status = "SYSTEM DISK - never usable (%s)" % ins["hard"]
        elif ins["flags"]:
            status = "needs serial confirmation: " + "; ".join(ins["flags"])
        else:
            status = "blank - candidate"
        print("%s   %s   serial %s   %s" % (n["path"], (n.get("model") or "?").strip(),
                                          (n.get("serial") or "?").strip(), fmt_size(int(n.get("size") or 0))))
        print("    by-id : %s" % (by_id_for(n["path"]) or "(none)"))
        print("    status: %s\n" % status)
    return 0


def print_plan(cfg, recs, mode, patterns, phases):
    print("\nMode: %s   patterns: %s   badblocks -b %d -c %d" %
          (mode.upper(), ", ".join(patterns), cfg.i("badblocks", "block_size"), cfg.i("badblocks", "blocks_at_once")))
    print("Phases: %s, verdict" % ", ".join(phases))
    print("Temperature: warn %d C, %s at %d C (resume below %d C)" %
          (cfg.i("temperature", "warn_c"), cfg.s("temperature", "action"), cfg.i("temperature", "abort_c"),
           cfg.i("temperature", "resume_c")))
    print("\n  #  %-18s %-16s %9s  device" % ("MODEL", "SERIAL", "SIZE"))
    for i, r in enumerate(recs, 1):
        print("  %d  %-18s %-16s %9s  %s" % (i, r["model"][:18], r["serial"][:16], fmt_size(r["size_bytes"]),
                                           r.get("by_id") or r["dev"]))
    size = max(r["size_bytes"] for r in recs)
    est, total = estimate(cfg, size, phases, patterns)
    print("\nEstimated at an average %d MB/s per drive (all drives run in parallel):" % cfg.i("test", "assumed_mb_s"))
    for p in phases:
        print("   %-11s %s" % (p, fmt_dur(est[p])))
    print("   %-11s %s   (the dashboard re-estimates from measured speed)" % ("TOTAL", fmt_dur(total)))


def print_commands(cfg, recs, mode, patterns, phases):
    """--dry-run: the exact commands each worker would run."""
    print("\nCommands each worker would run (DEV = the drive's device node):")
    sm = " ".join(shlex.split(cfg.s("tools", "smartctl")))
    dt = (" -d " + cfg.s("smart", "device_type")) if cfg.s("smart", "device_type") else ""
    for p in phases:
        if p == "baseline":
            print("  baseline    %s%s -x DEV > smart-baseline.txt" % (sm, dt))
        elif p == "short":
            print("  short       %s%s -t short DEV   (poll: %s -c)" % (sm, dt, sm))
        elif p in ("long", "final_long"):
            print("  %-11s %s%s -t long DEV    (poll every %ds with %s -c)" %
                  (p, sm, dt, cfg.i("smart", "poll_selftest_s"), sm))
        elif p == "badblocks":
            for i, pat in enumerate(patterns):
                print("  badblocks   %s -wsv -b %d -c %d -t %s -o badlist.txt DEV   (pattern %d/%d)" %
                      (" ".join(shlex.split(cfg.s("tools", "badblocks"))), cfg.i("badblocks", "block_size"),
                       cfg.i("badblocks", "blocks_at_once"), pat, i + 1, len(patterns)))
    print("  verdict     %s%s -x DEV > smart-final.txt ; compare with baseline" % (sm, dt))


def prepare_simulation(cfg):
    """--simulate: SMART is faked (tests/fake_smartctl.py) unless $SMARTCTL says otherwise;
    badblocks stays real (it happily tests plain files) unless $BADBLOCKS says otherwise."""
    if not os.environ.get("SMARTCTL"):
        cfg.d["tools"]["smartctl"] = "%s %s" % (sys.executable, os.path.join(HERE, "tests", "fake_smartctl.py"))
    os.environ.setdefault("FAKE_SMART_DIR", os.path.join(log_dir_of(cfg), "fake-smart"))


def cmd_start(args, cfg):
    simulate = args.simulate
    if args.mode:
        cfg.d["test"]["mode"] = args.mode
    if simulate:
        prepare_simulation(cfg)
    if not args.dry_run and not simulate and os.geteuid() != 0 and not os.environ.get("BURNIN_ALLOW_NONROOT"):
        die("must run as root (raw disk access).  Use sudo, or --dry-run / --simulate.")
    for tool in ("smartctl", "badblocks"):
        prog = shlex.split(cfg.s("tools", tool))
        if not which(prog[0]):
            die("%s not found.  Install with: apt install smartmontools e2fsprogs" % tool)
    mode, patterns, phases = run_settings(cfg)

    # --- 1. which drives? -------------------------------------------------------------
    specs = [s.strip() for s in (args.drives.split(",") if args.drives else cfg.lst("drives", "drives")) if s.strip()]
    auto = args.auto or (not specs and cfg.b("drives", "auto_detect"))
    if auto and not simulate:
        cands, skipped = auto_detect(cfg)
        print("Auto-detect (model filter '%s'): %d candidate(s)" % (cfg.s("drives", "auto_model_filter"), len(cands)))
        for n in cands:
            print("   candidate  %s  %s  %s  %s" % (by_id_for(n["path"]) or n["path"], (n.get("model") or "").strip(),
                                                  (n.get("serial") or "").strip(), fmt_size(int(n.get("size") or 0))))
        for label, why in skipped:
            print("   skipped    %s  -> %s" % (label, why))
        specs += [(n.get("serial") or "").strip() for n in cands]
    if not specs:
        die("no drives selected.  Edit [drives] in %s, or pass --drives, or use --auto.  "
            "(Run '%s list' to see what is installed.)" % (args.config, os.path.basename(sys.argv[0])))

    recs, seen = [], set()
    for spec in specs:
        try:
            rec = describe_drive(spec, cfg, simulate)
        except (ValueError, RuntimeError) as exc:
            die("%s: %s" % (spec, exc))
        if rec["serial"] in seen:
            die("%s resolves to a drive already listed (serial %s)" % (spec, rec["serial"]))
        seen.add(rec["serial"])
        recs.append(rec)

    # --- 2. safety: refuse / confirm by serial --------------------------------------------
    accepted = []
    for rec in recs:
        if rec["hard"]:
            print("\nREFUSED %s (serial %s): %s." % (rec["by_id"] or rec["dev"], rec["serial"], rec["hard"]))
            continue
        if rec["flags"]:
            print("\n*** %s  %s  serial %s  looks IN USE:" % (rec["by_id"] or rec["dev"], rec["model"], rec["serial"]))
            for f in rec["flags"]:
                print("      - %s" % f)
            ok = rec["serial"] in (args.confirm_serial or [])
            if not ok and not args.dry_run:
                if not sys.stdin.isatty():
                    print("   not confirmed (no terminal; pass --confirm-serial %s to override) - skipping." % rec["serial"])
                    continue
                typed = input("   ALL DATA ON IT WILL BE DESTROYED.  Type its serial number (%s) to include it, "
                              "anything else skips it: " % rec["serial"]).strip()
                ok = typed == rec["serial"]
            if not ok and not args.dry_run:
                print("   skipped.")
                continue
            if args.dry_run:
                print("   (dry-run: would ask you to type the serial)")
        rec["confirmed"] = bool(rec["flags"])
        accepted.append(rec)
    if not accepted:
        die("no usable drives left - nothing to do.")
    recs = accepted

    print_plan(cfg, recs, mode, patterns, phases)
    if args.dry_run:
        print_commands(cfg, recs, mode, patterns, phases)
        print("\nDRY RUN - nothing was written and no disk was touched.")
        return 0

    # --- 3. last chance -------------------------------------------------------------------
    log_dir = log_dir_of(cfg)
    os.makedirs(log_dir, exist_ok=True)
    prev = latest_run(log_dir)
    if prev and active_workers(prev):
        die("a burn-in is already running (%s).  Use 'attach' / 'status', or 'abort' first." % prev)
    if not args.yes:
        print("\n*** THIS WILL ERASE EVERYTHING ON THE %d DRIVE(S) ABOVE. ***" % len(recs))
        if not sys.stdin.isatty():
            die("no terminal to confirm on; re-run with --yes if you are sure.")
        if input("Type YES to start: ").strip() != "YES":
            print("Cancelled.")
            return 1

    # --- 4. create the run and launch the workers -----------------------------------------------
    stamp = time.strftime("run-%Y%m%d-%H%M%S")
    run_dir = os.path.join(log_dir, stamp)
    os.makedirs(run_dir)
    run = {"version": VERSION, "created": time.time(), "mode": mode, "patterns": patterns, "phases": phases,
           "simulate": simulate, "config": public_config(cfg), "conf_path": os.path.abspath(args.config),
           "host": os.uname().nodename,
           "drives": [{k: r[k] for k in ("serial", "model", "size_bytes", "dev", "by_id", "firmware", "sectors", "confirmed")}
                      for r in recs]}
    atomic_write_json(os.path.join(run_dir, "run.json"), run)
    cur = os.path.join(log_dir, "current")
    try:
        if os.path.islink(cur):
            os.unlink(cur)
        os.symlink(stamp, cur)
    except OSError:
        pass
    if cfg.b("display", "disable_blanking"):
        disable_blanking()
    for rec in recs:
        pid = spawn_worker(run_dir, rec["serial"])
        print("started worker for %s (pid %d)" % (rec["serial"], pid))
    maybe_spawn_notifier(cfg, run_dir)
    print("\nRun directory: %s" % run_dir)
    print("Tests now run in the background; closing this terminal does not stop them.")
    if args.no_attach or not sys.stdout.isatty():
        print("View them with:  burnin.sh attach    (or: burnin.sh status)")
        return 0
    time.sleep(1.5)
    return dashboard_main(run_dir, cfg)


def cmd_resume(args, cfg):
    run_dir = args.run or latest_run(log_dir_of(cfg))
    if not run_dir:
        die("no run found in %s" % log_dir_of(cfg))
    run = read_json(os.path.join(run_dir, "run.json"))
    if not run.get("simulate") and os.geteuid() != 0 and not os.environ.get("BURNIN_ALLOW_NONROOT"):
        die("must run as root")
    if run.get("simulate"):
        os.environ.setdefault("FAKE_SMART_DIR", os.path.join(os.path.dirname(run_dir), "fake-smart"))
    started = 0
    for st in load_states(run_dir, run):
        eff = effective_status(st)
        if eff in FINAL_STATUSES:
            print("%s: already finished (%s)" % (st["serial"], st.get("verdict")))
        elif eff in ("running", "paused"):
            print("%s: worker is still running (pid %s)" % (st["serial"], st.get("pid")))
        else:
            ph = st.get("phase") or "start"
            print("%s: resuming at phase '%s' (status was %s)" % (st["serial"], ph, eff))
            spawn_worker(run_dir, st["serial"])
            started += 1
    maybe_spawn_notifier(cfg, run_dir)
    if started and cfg.b("display", "disable_blanking"):
        disable_blanking()
    print("%d worker(s) started." % started)
    if started and not args.no_attach and sys.stdout.isatty():
        time.sleep(1.5)
        return dashboard_main(run_dir, cfg)
    return 0


def cmd_abort(args, cfg):
    run_dir = args.run or latest_run(log_dir_of(cfg))
    if not run_dir:
        die("no run found")
    n = 0
    for st in load_states(run_dir):
        if args.serial and st["serial"] != args.serial:
            continue
        if st.get("status") in ("running", "paused") and pid_alive(st.get("pid")):
            os.kill(int(st["pid"]), signal.SIGTERM)
            print("sent SIGTERM to worker for %s (pid %s)" % (st["serial"], st["pid"]))
            n += 1
    deadline = time.time() + 20
    while n and time.time() < deadline and active_workers(run_dir):
        time.sleep(0.5)
    print("%d worker(s) asked to stop.  Drives keep their state; 'burnin.sh resume' continues them." % n)
    if not args.serial:
        stop_notifier(run_dir)
        # Cover the race where the notifier exited before workers finished writing
        # aborted state; this is a no-op if the hook is off or already cleared.
        try:
            sync_serverstatus(cfg, run_dir, load_states(run_dir))
        except Exception:
            pass
    return 0


def disable_blanking():
    """Linux console: same as `setterm -blank 0 -powersave off` (works on the VGA console only)."""
    if os.environ.get("TERM", "") == "linux":
        try:
            with open("/dev/tty0" if os.access("/dev/tty0", os.W_OK) else "/dev/tty", "w") as tty:
                tty.write("\033[9;0]\033[14;0]")
        except OSError:
            pass


# --------------------------------------------------------------------------------------
# Reports (report.txt, report.md, report.html in the run directory)
# --------------------------------------------------------------------------------------
def smart_table(st):
    """Rows [(id, name, base_raw, final_raw, delta)] for the baseline-vs-final table."""
    base = (st.get("baseline") or {}).get("attrs", {})
    fin = (st.get("final") or st.get("current") or {}).get("attrs", {})
    rows = []
    for aid in sorted(set(base) | set(fin), key=int):
        b, f = base.get(aid), fin.get(aid)
        braw = b["raw"] if b else None
        fraw = f["raw"] if f else None
        changed = braw != fraw
        if int(aid) in REPORT_ATTRS or changed:
            name = (f or b)["name"]
            delta = (fraw - braw) if (braw is not None and fraw is not None) else None
            rows.append((int(aid), name, braw, fraw, delta))
    return rows


def drive_summary(st):
    verdict = st.get("verdict") or {"queued": "NOT STARTED", "running": "IN PROGRESS", "paused": "IN PROGRESS",
                                    "aborted": "ABORTED", "error": "ERROR"}.get(st.get("status"), "IN PROGRESS")
    phases = []
    for p in (st.get("plan") or []) + ["verdict"]:
        ph = (st.get("phases") or {}).get(p, {"status": "pending"})
        dur = (ph["t_end"] - ph["t_start"]) if ph.get("t_end") and ph.get("t_start") else None
        phases.append((p, ph.get("status", "pending"), fmt_dur(dur) if dur is not None else "--", ph.get("detail", "")))
    return verdict, phases


def build_reports(run_dir):
    """Write the three report files.  Safe to call any time (partial runs say IN PROGRESS)."""
    lockf = open(os.path.join(run_dir, "report.lock"), "w")
    fcntl.flock(lockf, fcntl.LOCK_EX)
    try:
        run = read_json(os.path.join(run_dir, "run.json"), {})
        states = load_states(run_dir, run)
        title = "Drive burn-in report - %s" % os.path.basename(run_dir)
        started = min([s["t_started"] for s in states if s.get("t_started")] or [run.get("created")])
        ended = max([s.get("t_updated", 0) for s in states] or [0])
        meta = [("Host", run.get("host", "?")), ("Mode", run.get("mode", "?").upper()),
                ("Patterns", ", ".join(run.get("patterns", []))), ("Phases", ", ".join(run.get("phases", []))),
                ("Started", time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(started)) if started else "--"),
                ("Last update", time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ended)) if ended else "--"),
                ("Tool", "drive-burnin %s%s" % (run.get("version", ""), " (SIMULATED)" if run.get("simulate") else ""))]
        blocks = []
        for st in states:
            verdict, phases = drive_summary(st)
            blocks.append({"st": st, "verdict": verdict, "phases": phases, "smart": smart_table(st)})
        _write_text_report(run_dir, title, meta, blocks)
        _write_md_report(run_dir, title, meta, blocks)
        _write_html_report(run_dir, title, meta, blocks)
    finally:
        fcntl.flock(lockf, fcntl.LOCK_UN)
        lockf.close()


def _fmt_opt(v):
    return "--" if v is None else str(v)


def _drive_head(b):
    st = b["st"]
    return "%s  %s  %s" % (st["serial"], st.get("model", ""), fmt_size(st.get("size_bytes", 0)))


def _write_text_report(run_dir, title, meta, blocks):
    L = [title, "=" * len(title), ""]
    L += ["%-12s %s" % (k + ":", v) for k, v in meta]
    L += ["", "SUMMARY", "-------"]
    for b in blocks:
        L.append("  %-12s %s" % (b["verdict"], _drive_head(b)))
    for b in blocks:
        st = b["st"]
        L += ["", "=" * 78, "%s   ->   %s" % (_drive_head(b), b["verdict"]), "=" * 78]
        L.append("device: %s   resumes: %s   max temp: %s C" % (st.get("by_id") or st.get("dev"), st.get("resumes", 0),
                                                              _fmt_opt(st.get("temp_max"))))
        bb = st.get("bb", {})
        L.append("badblocks errors (read/write/corrupt): %s/%s/%s" % (bb.get("read", 0), bb.get("write", 0), bb.get("corrupt", 0)))
        if st.get("fail_reasons"):
            L.append("FAIL REASONS:")
            L += ["  - " + r for r in st["fail_reasons"]]
        L += ["", "Phases:"]
        L += ["  %-11s %-8s %-9s %s" % p for p in b["phases"]]
        L += ["", "SMART attributes, raw value (baseline -> final):",
              "  %4s  %-26s %14s %14s %8s" % ("ID", "Attribute", "Baseline", "Final", "Delta")]
        for aid, name, braw, fraw, delta in b["smart"]:
            flag = "  <--" if delta and aid in (5, 187, 196, 197, 198, 199) else ""
            L.append("  %4d  %-26s %14s %14s %8s%s" % (aid, name, _fmt_opt(braw), _fmt_opt(fraw), _fmt_opt(delta), flag))
        d = st.get("delta") or {}
        L.append("  ATA error log entries: delta %s" % d.get("ata_errors", 0))
    _atomic_text(os.path.join(run_dir, "report.txt"), "\n".join(L) + "\n")


def _write_md_report(run_dir, title, meta, blocks):
    L = ["# " + title, ""]
    L += ["- **%s:** %s" % (k, v) for k, v in meta]
    L += ["", "## Summary", "", "| Verdict | Drive |", "|---|---|"]
    L += ["| **%s** | %s |" % (b["verdict"], _drive_head(b)) for b in blocks]
    for b in blocks:
        st = b["st"]
        bb = st.get("bb", {})
        L += ["", "## %s - %s" % (_drive_head(b), b["verdict"]), "",
              "Device `%s`, resumes %s, max temp %s C, badblocks errors r/w/c %s/%s/%s." %
              (st.get("by_id") or st.get("dev"), st.get("resumes", 0), _fmt_opt(st.get("temp_max")),
               bb.get("read", 0), bb.get("write", 0), bb.get("corrupt", 0))]
        if st.get("fail_reasons"):
            L += ["", "**Fail reasons**", ""] + ["- " + r for r in st["fail_reasons"]]
        L += ["", "| Phase | Status | Duration | Detail |", "|---|---|---|---|"]
        L += ["| %s | %s | %s | %s |" % p for p in b["phases"]]
        L += ["", "| ID | Attribute | Baseline | Final | Delta |", "|---|---|---:|---:|---:|"]
        L += ["| %d | %s | %s | %s | %s |" % (a, n, _fmt_opt(x), _fmt_opt(y), _fmt_opt(d)) for a, n, x, y, d in b["smart"]]
    _atomic_text(os.path.join(run_dir, "report.md"), "\n".join(L) + "\n")


def _write_html_report(run_dir, title, meta, blocks):
    e = html.escape
    colour = {"PASS": "#1a7f37", "FAIL": "#cf222e"}
    H = ["<!doctype html><html><head><meta charset='utf-8'><title>%s</title><style>"
         "body{font-family:sans-serif;margin:2em;max-width:60em}table{border-collapse:collapse;margin:.6em 0}"
         "td,th{border:1px solid #ccc;padding:.2em .6em;text-align:left}td.n{text-align:right;font-family:monospace}"
         ".v{font-weight:bold;padding:.1em .5em;color:#fff;border-radius:3px}</style></head><body>" % e(title),
         "<h1>%s</h1><ul>" % e(title)]
    H += ["<li><b>%s:</b> %s</li>" % (e(k), e(v)) for k, v in meta]
    H.append("</ul><h2>Summary</h2><table><tr><th>Verdict</th><th>Drive</th></tr>")
    for b in blocks:
        H.append("<tr><td><span class='v' style='background:%s'>%s</span></td><td>%s</td></tr>" %
                 (colour.get(b["verdict"], "#9a6700"), e(b["verdict"]), e(_drive_head(b))))
    H.append("</table>")
    for b in blocks:
        st = b["st"]
        bb = st.get("bb", {})
        H.append("<h2>%s <span class='v' style='background:%s'>%s</span></h2>" %
                 (e(_drive_head(b)), colour.get(b["verdict"], "#9a6700"), e(b["verdict"])))
        H.append("<p>Device <code>%s</code>, resumes %s, max temp %s &deg;C, badblocks errors (r/w/c) %s/%s/%s</p>" %
                 (e(st.get("by_id") or st.get("dev") or ""), st.get("resumes", 0), _fmt_opt(st.get("temp_max")),
                  bb.get("read", 0), bb.get("write", 0), bb.get("corrupt", 0)))
        if st.get("fail_reasons"):
            H.append("<p><b>Fail reasons</b></p><ul>%s</ul>" % "".join("<li>%s</li>" % e(r) for r in st["fail_reasons"]))
        H.append("<table><tr><th>Phase</th><th>Status</th><th>Duration</th><th>Detail</th></tr>")
        H += ["<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>" % tuple(e(str(x)) for x in p) for p in b["phases"]]
        H.append("</table><table><tr><th>ID</th><th>Attribute</th><th>Baseline</th><th>Final</th><th>Delta</th></tr>")
        for a, n, x, y, d in b["smart"]:
            bad = " style='background:#ffebe9'" if d and a in (5, 187, 196, 197, 198, 199) else ""
            H.append("<tr%s><td>%d</td><td>%s</td><td class='n'>%s</td><td class='n'>%s</td><td class='n'>%s</td></tr>" %
                     (bad, a, e(n), _fmt_opt(x), _fmt_opt(y), _fmt_opt(d)))
        H.append("</table>")
    H.append("</body></html>")
    _atomic_text(os.path.join(run_dir, "report.html"), "\n".join(H))


def _atomic_text(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)


# --------------------------------------------------------------------------------------
# View model shared by the curses dashboard and the plain-text `status` command
# --------------------------------------------------------------------------------------
STATUS_LABEL = {"queued": "QUEUED", "running": "RUNNING", "paused": "HOT-PAUSED", "passed": "PASSED",
                "failed": "FAILED", "aborted": "ABORTED", "error": "ERROR", "stalled": "STALLED"}


def tolerance_state(cfg, key, value):
    """0 = zero, 1 = non-zero but within tolerance, 2 = over tolerance."""
    if value <= 0:
        return 0
    tol = cfg.i("criteria", key)
    return 1 if (tol < 0 or value <= tol) else 2


def drive_view(st, cfg, now):
    """Everything the UI needs for one drive, already formatted."""
    status = effective_status(st, now)
    d = st.get("delta") or compute_delta(None, None)
    bb = st.get("bb") or {"read": 0, "write": 0, "corrupt": 0}
    bb_tot = bb["read"] + bb["write"] + bb["corrupt"]
    smart_items = [("realloc", d["realloc"], tolerance_state(cfg, "max_new_reallocated", d["realloc"])),
                   ("pend", d["pending"], tolerance_state(cfg, "max_new_pending", d["pending"])),
                   ("offl", d["offline"], tolerance_state(cfg, "max_new_offline_uncorrectable", d["offline"])),
                   ("crc", d["crc"], tolerance_state(cfg, "max_new_crc", d["crc"]))]
    worst = max([s[2] for s in smart_items] + [tolerance_state(cfg, "max_badblocks_errors", bb_tot)])
    health = "green"
    if worst == 1 or st.get("warnings"):
        health = "yellow"
    if status in ("failed", "error", "stalled") or worst == 2 or st.get("fail_reasons"):
        health = "red"
    elif status in ("aborted", "paused"):
        health = "yellow"
    t_start = st.get("t_started")
    if status in FINAL_STATUSES or status == "aborted":
        elapsed = (st.get("t_updated", now) - t_start) if t_start else None
    else:
        elapsed = (now - t_start) if t_start else None
    live = status in ("running", "paused")
    eta_p = max(0, st["eta_phase_at"] - now) if live and st.get("eta_phase_at") else None
    eta_t = max(0, st["eta_total_at"] - now) if live and st.get("eta_total_at") else None
    chips = []
    for p in (st.get("plan") or []):
        ph = (st.get("phases") or {}).get(p, {"status": "pending"})
        s = ph.get("status", "pending")
        if s == "done":
            chips.append((PHASE_LABEL[p], "OK", "green"))
        elif s == "failed":
            chips.append((PHASE_LABEL[p], "FAIL", "red"))
        elif s == "running":
            chips.append((PHASE_LABEL[p], "%d%%" % int(st.get("phase_frac", 0) * 100), "cyan"))
        else:
            chips.append((PHASE_LABEL[p], "--", "grey"))
    phase = st.get("phase") or "-"
    info = ""
    if phase == "badblocks" and live:
        info = "P%d/%d %s %s %.0fMB/s" % (st.get("pat_idx", 0) + 1, st.get("pat_total", 1), st.get("pattern", ""),
                                         "WR" if st.get("io") == "write" else "RD", st.get("mbps", 0))
    elif phase in ("long", "final_long") and live:
        info = "read ~%.0fMB/s" % st.get("mbps", 0)
    elif phase == "short" and live:
        info = "short test"
    return {"st": st, "status": status, "label": STATUS_LABEL.get(status, status.upper()), "health": health,
            "elapsed": elapsed, "eta_phase": eta_p, "eta_total": eta_t, "chips": chips, "info": info,
            "phase": phase, "phase_frac": st.get("phase_frac", 0.0), "overall": st.get("overall_frac", 0.0),
            "smart": smart_items, "bb": bb, "bb_tot": bb_tot, "temp": st.get("temp"),
            "poh": attr_raw(st.get("current"), ATTR_POH), "live": live,
            "dev": os.path.basename(st.get("dev", "") or ""), "size": fmt_size(st.get("size_bytes", 0)).replace(" ", "")}


def cmd_status(args, cfg):
    run_dir = args.run or latest_run(log_dir_of(cfg))
    if not run_dir:
        print("No burn-in run found in %s" % log_dir_of(cfg))
        return 1
    run = read_json(os.path.join(run_dir, "run.json"), {})
    now = time.time()
    views = [drive_view(s, cfg, now) for s in load_states(run_dir, run)]
    etas = [v["eta_total"] for v in views if v["eta_total"] is not None]
    print("Run %s   mode %s   %d drive(s)   total ETA %s%s" %
          (os.path.basename(run_dir), run.get("mode", "?").upper(), len(views), fmt_dur(max(etas)) if etas else "--",
           ("  (ends ~%s)" % fmt_clock(now + max(etas))) if etas else ""))
    for i, v in enumerate(views, 1):
        st = v["st"]
        print("\n[%d] %s  %s  %s  %s   %s" % (i, st["serial"], st.get("model", ""), v["size"], v["dev"], v["label"]))
        print("    phase %-10s %5.1f%% (ETA %s)   overall %5.1f%% (ETA %s, elapsed %s)" %
              (v["phase"], v["phase_frac"] * 100, fmt_dur(v["eta_phase"]), v["overall"] * 100,
               fmt_dur(v["eta_total"]), fmt_dur(v["elapsed"])))
        print("    %s   temp %sC   %s" % ("  ".join("%s:%s" % (c[0], c[1]) for c in v["chips"]),
                                          _fmt_opt(v["temp"]), v["info"]))
        print("    SMART delta: %s   badblocks r/w/c %d/%d/%d" %
              ("  ".join("%s %+d" % (n, x) for n, x, _ in v["smart"]), v["bb"]["read"], v["bb"]["write"], v["bb"]["corrupt"]))
        if st.get("verdict"):
            print("    VERDICT: %s%s" % (st["verdict"], "  - " + "; ".join(st["fail_reasons"]) if st["fail_reasons"] else ""))
        elif st.get("fail_reasons"):
            print("    FAIL CRITERIA TRIPPED: %s" % "; ".join(st["fail_reasons"]))
        if v["status"] == "stalled":
            print("    worker process is gone (reboot/crash?) - run: burnin.sh resume")
        print("    last event: %s" % st.get("last_event", ""))
    if os.path.exists(os.path.join(run_dir, "report.txt")):
        print("\nReport: %s/report.{txt,md,html}" % run_dir)
    return 0


# --------------------------------------------------------------------------------------
# Curses dashboard
# --------------------------------------------------------------------------------------
class Dash:
    """Full-screen viewer.  It only reads state files, so it can be closed ('q') and
    re-opened at will without affecting the running tests."""

    def __init__(self, scr, run_dir, cfg):
        self.scr, self.run_dir, self.cfg = scr, run_dir, cfg
        self.sel = 0
        self.mode = "main"          # main | log | detail
        self.log_off = 0
        self.refresh = max(1.0, cfg.f("display", "refresh_s"))
        self.solid = cfg.s("display", "bar_style").lower() != "ascii"
        self.runinfo = read_json(os.path.join(run_dir, "run.json"), {})
        self.views = []
        self.init_colors()

    # ---- colors ---------------------------------------------------------------------
    def init_colors(self):
        self.color = False
        self.attrs = {k: curses.A_NORMAL for k in
                      ("green", "yellow", "red", "cyan", "grey", "title", "foot", "fg", "fy", "fr", "track", "fc")}
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        if not curses.has_colors():
            self.attrs.update(title=curses.A_REVERSE, foot=curses.A_REVERSE, fg=curses.A_REVERSE,
                              fy=curses.A_REVERSE, fr=curses.A_REVERSE | curses.A_BOLD, fc=curses.A_REVERSE,
                              red=curses.A_BOLD, grey=curses.A_DIM)
            return
        curses.start_color()
        try:
            curses.use_default_colors()
            bg = -1
        except curses.error:
            bg = curses.COLOR_BLACK
        C = curses
        pairs = [("green", C.COLOR_GREEN, bg), ("yellow", C.COLOR_YELLOW, bg), ("red", C.COLOR_RED, bg),
                 ("cyan", C.COLOR_CYAN, bg), ("grey", C.COLOR_WHITE, bg),
                 ("title", C.COLOR_WHITE, C.COLOR_BLUE), ("foot", C.COLOR_BLACK, C.COLOR_WHITE),
                 ("fg", C.COLOR_BLACK, C.COLOR_GREEN), ("fy", C.COLOR_BLACK, C.COLOR_YELLOW),
                 ("fr", C.COLOR_WHITE, C.COLOR_RED), ("track", C.COLOR_WHITE, C.COLOR_BLUE),
                 ("fc", C.COLOR_BLACK, C.COLOR_CYAN)]
        for i, (name, fg, b) in enumerate(pairs, 1):
            curses.init_pair(i, fg, b)
            self.attrs[name] = curses.color_pair(i)
        for k in ("green", "yellow", "red", "cyan"):
            self.attrs[k] |= curses.A_BOLD
        self.attrs["title"] |= curses.A_BOLD
        self.color = True

    # ---- drawing primitives -------------------------------------------------------------
    def put(self, y, x, text, attr=None):
        H, W = self.scr.getmaxyx()
        if y < 0 or y >= H or x >= W:
            return
        text = text[:max(0, W - x)]
        if y == H - 1 and x + len(text) >= W:      # writing the bottom-right cell raises an error
            text = text[:max(0, W - x - 1)]
        try:
            self.scr.addstr(y, x, text, self.attrs[attr] if isinstance(attr, str) else (attr or 0))
        except curses.error:
            pass

    def fill_row(self, y, attr):
        H, W = self.scr.getmaxyx()
        self.put(y, 0, " " * (W - (1 if y == H - 1 else 0)), attr)

    def bar(self, y, x, w, frac, health):
        w = max(4, w)
        n = int(round(w * max(0.0, min(1.0, frac))))
        if frac > 0 and n == 0:
            n = 1
        if self.solid:
            fill = {"green": "fg", "yellow": "fy", "red": "fr"}.get(health, "fg")
            self.put(y, x, " " * n, fill)
            self.put(y, x + n, " " * (w - n), "track")
        else:
            self.put(y, x, "#" * n, health)
            self.put(y, x + n, "-" * (w - n), "grey")

    # ---- data -----------------------------------------------------------------------------
    def load(self):
        now = time.time()
        self.views = [drive_view(s, self.cfg, now) for s in load_states(self.run_dir, self.runinfo)]
        self.sel = min(self.sel, max(0, len(self.views) - 1))
        self.now = now

    # ---- screens ----------------------------------------------------------------------------
    def draw(self):
        self.scr.erase()
        H, W = self.scr.getmaxyx()
        if H < 8 or W < 50:
            self.put(0, 0, "terminal too small (%dx%d); need >= 50x8, 80x25 is best" % (W, H))
        elif self.mode == "log":
            self.draw_log(H, W)
        elif self.mode == "detail":
            self.draw_detail(H, W)
        else:
            self.draw_main(H, W)
        self.scr.refresh()

    def header(self, W):
        v = self.views
        run = self.runinfo
        etas = [x["eta_total"] for x in v if x["eta_total"] is not None]
        started = min([x["st"]["t_started"] for x in v if x["st"].get("t_started")] or [run.get("created", self.now)])
        self.fill_row(0, "title")
        left = " DRIVE BURN-IN  %s  %d drive%s  started %s" % (run.get("mode", "?").upper(), len(v),
                                                               "" if len(v) == 1 else "s", fmt_clock(started))
        right = ("total ETA %s " % fmt_dur(max(etas))) if etas else "finished "
        self.put(0, 0, left, "title")
        if len(left) + len(right) + 2 <= W:
            self.put(0, W - len(right), right, "title")
        cnt = collections.Counter(x["status"] for x in v)
        sim = "  [SIMULATED]" if run.get("simulate") else ""
        line = " elapsed %s  running %d  pass %d  fail %d%s%s" % (
            fmt_dur(self.now - started), cnt["running"] + cnt["paused"], cnt["passed"], cnt["failed"],
            ("  stalled %d" % cnt["stalled"]) if cnt["stalled"] else "", sim)
        self.put(1, 0, line, "fg" if False else None)
        if etas:
            end = "ends ~%s " % fmt_clock(self.now + max(etas))
            if len(line) + len(end) + 2 <= W:
                self.put(1, W - len(end), end, "cyan")

    def draw_main(self, H, W):
        self.header(W)
        n = len(self.views)
        avail = H - 4
        if n * 6 - 1 <= avail:
            style, per, gap = "full", 5, 1
        elif n * 5 <= avail:
            style, per, gap = "full", 5, 0
        elif n * 3 <= avail:
            style, per, gap = "mid", 3, 0
        else:
            style, per, gap = "min", 1, 0
        shown = min(n, max(1, avail // (per + gap)))
        y = 2
        for i in range(shown):
            v = self.views[i]
            if style == "full":
                self.draw_full(y, W, i, v)
            elif style == "mid":
                self.draw_mid(y, W, i, v)
            else:
                self.draw_min(y, W, i, v)
            y += per + gap
        spare = (H - 3) - y
        if spare >= 5 and shown == n:      # big screen: show a merged tail of the worker logs
            self.put(y, 1, "Recent events", "grey")
            for k, (ts, ser, msg) in enumerate(self.recent_events(spare - 1)):
                attr = "red" if ("FAIL" in msg or "ERROR" in msg) else "yellow" if ("WARN" in msg or "HOT" in msg) else None
                self.put(y + 1 + k, 1, ("%s %-6s %s" % (ts[11:], ser[-6:], msg))[:W - 2], attr)
        if shown < n:
            self.put(H - 3, 1, "+%d more drive(s) not shown - enlarge the window or use 'status'" % (n - shown), "yellow")
        # event line + footer
        ev = max(self.views, key=lambda x: x["st"].get("last_event_ts", 0)) if self.views else None
        if ev and ev["st"].get("last_event"):
            lvl = {"fail": "red", "warn": "yellow", "ok": "green"}.get(ev["st"].get("last_event_level"), "cyan")
            self.put(H - 2, 0, (" %s %s: %s" % (time.strftime("%H:%M", time.localtime(ev["st"]["last_event_ts"])),
                                               ev["st"]["serial"][-6:], ev["st"]["last_event"]))[:W - 1], lvl)
        self.fill_row(H - 1, "foot")
        done = self.views and all(x["status"] in FINAL_STATUSES for x in self.views)
        keys = " q detach  l log  d detail  1-%d select" % max(1, min(9, n))
        if done:
            keys = " ALL DONE - report in run dir.  q quit  l log  d detail"
        self.put(H - 1, 0, keys, "foot")
        tag = "q = tests keep running "
        if not done:
            self.put(H - 1, W - len(tag) - 1, tag, "foot")

    def recent_events(self, count):
        """Newest `count` lines of all worker.log files, merged by timestamp."""
        rows = []
        for v in self.views:
            path = os.path.join(self.run_dir, safe_name(v["st"]["serial"]), "worker.log")
            try:
                with open(path, "rb") as fh:
                    fh.seek(0, os.SEEK_END)
                    fh.seek(max(0, fh.tell() - 6000))
                    lines = fh.read().decode("utf-8", "replace").splitlines()[-count:]
            except OSError:
                continue
            for ln in lines:
                if len(ln) > 21 and ln[4] == "-" and ln[10] == " ":
                    rows.append((ln[:19], v["st"]["serial"], ln[21:]))
        rows.sort(key=lambda r: r[0])
        return rows[-count:]

    def status_attr(self, v):
        return {"green": "green", "yellow": "yellow", "red": "red"}[v["health"]]

    def smart_line(self, y, x, v):
        self.put(y, x, "SMART ", "grey")
        x += 6
        for name, val, state in v["smart"]:
            attr = ["green", "yellow", "red"][state]
            txt = "%s %+d" % (name, val) if val else "%s +0" % name
            self.put(y, x, txt, attr if state else None)
            x += len(txt) + 2
        bbs = "bb %d/%d/%d" % (v["bb"]["read"], v["bb"]["write"], v["bb"]["corrupt"])
        self.put(y, x, bbs, "red" if v["bb_tot"] else None)
        x += len(bbs) + 2
        if v["poh"]:
            self.put(y, x, "PoH %dh" % v["poh"], "grey")

    def temp_attr(self, t):
        if t is None:
            return "grey"
        if t >= self.cfg.i("temperature", "abort_c"):
            return "red"
        return "yellow" if t >= self.cfg.i("temperature", "warn_c") else "green"

    def draw_full(self, y, W, i, v):
        st = v["st"]
        hl = "title" if i == self.sel and len(self.views) > 1 else None
        # line 1: identity + status
        self.put(y, 0, " %d " % (i + 1), hl or "cyan")
        self.put(y, 4, "%-12s" % st["serial"][:12], "cyan" if not hl else hl)
        self.put(y, 18, "%-16s" % st.get("model", "")[:16])
        self.put(y, 36, "%-7s" % v["size"])
        self.put(y, 44, v["dev"][:8], "grey")
        lab = " %s " % v["label"]
        self.put(y, W - len(lab) - 1, lab, {"green": "fg", "yellow": "fy", "red": "fr"}[v["health"]])
        # line 2: phase chips + live info
        x = 3
        for name, val, col in v["chips"]:
            txt = "%s %s" % (name, val)
            self.put(y + 1, x, txt, col)
            x += len(txt) + 2
        if v["info"] or v["temp"] is not None:
            t = "%dC" % v["temp"] if v["temp"] is not None else ""
            right = (v["info"] + "  " if v["info"] else "") + t
            x0 = max(x + 1, W - len(right) - 1)
            self.put(y + 1, x0, v["info"] + "  " if v["info"] else "", "cyan")
            self.put(y + 1, x0 + len(v["info"]) + (2 if v["info"] else 0), t, self.temp_attr(v["temp"]))
        # lines 3-4: bars
        done = v["status"] in FINAL_STATUSES
        for row, (label, frac, eta) in enumerate((("Phase  ", v["phase_frac"], v["eta_phase"]),
                                                  ("Total  ", v["overall"], v["eta_total"]))):
            yy = y + 2 + row
            if done:   # passed -> full bars; failed -> show where it stopped
                frac, eta = ((1.0 if v["status"] == "passed" else st.get("frac_at_end", 0.0)) if row == 0 else frac), None
                if row == 1 and v["status"] == "passed":
                    frac = 1.0
            tail = "%3d%%  %s" % (int(frac * 100), ("ETA %-7s" % fmt_dur(eta)) if eta is not None else "")
            if row == 1 and v["elapsed"] is not None:
                tail += " el %s" % fmt_dur(v["elapsed"])
            bw = max(8, W - 3 - len(label) - 1 - 2 - 26)   # leave room for '] 43%  ETA 3d13h el 3d00h'
            self.put(yy, 3, label, "grey")
            self.put(yy, 3 + len(label), "[", "grey")
            self.bar(yy, 4 + len(label), bw, frac, v["health"])
            self.put(yy, 4 + len(label) + bw, "] ", "grey")
            self.put(yy, 6 + len(label) + bw, tail)
        # line 5: SMART
        if st.get("verdict") == "FAIL" or (v["status"] in ("failed", "error") and st.get("fail_reasons")):
            self.put(y + 4, 3, ("FAIL: " + "; ".join(st.get("fail_reasons") or []))[:W - 4], "red")
        elif v["status"] == "stalled":
            self.put(y + 4, 3, "worker process is gone (reboot/crash). Run: burnin.sh resume", "red")
        else:
            self.smart_line(y + 4, 3, v)

    def draw_mid(self, y, W, i, v):
        st = v["st"]
        self.put(y, 0, " %d " % (i + 1), "title" if i == self.sel else "cyan")
        self.put(y, 4, "%-12s" % st["serial"][:12], "cyan")
        self.put(y, 17, "%-9s %s" % (v["phase"], v["info"]))
        if v["temp"] is not None:
            self.put(y, W - 22, "%dC" % v["temp"], self.temp_attr(v["temp"]))
        lab = " %s " % v["label"]
        self.put(y, W - len(lab) - 1, lab, {"green": "fg", "yellow": "fy", "red": "fr"}[v["health"]])
        half = (W - 4) // 2
        bw = half - 14
        self.put(y + 1, 3, "ph", "grey")
        self.bar(y + 1, 6, bw, v["phase_frac"], v["health"])
        self.put(y + 1, 6 + bw, " %3d%% %s" % (int(v["phase_frac"] * 100), fmt_dur(v["eta_phase"]) if v["eta_phase"] is not None else ""))
        x2 = 4 + half
        self.put(y + 1, x2, "tot", "grey")
        self.bar(y + 1, x2 + 4, bw, v["overall"], v["health"])
        self.put(y + 1, x2 + 4 + bw, " %3d%% %s" % (int(v["overall"] * 100), fmt_dur(v["eta_total"]) if v["eta_total"] is not None else ""))
        self.smart_line(y + 2, 3, v)

    def draw_min(self, y, W, i, v):
        st = v["st"]
        txt = " %d %-10s %-9s %3d%% tot %3d%% ETA %-7s %s" % (
            i + 1, st["serial"][:10], v["phase"][:9], int(v["phase_frac"] * 100), int(v["overall"] * 100),
            fmt_dur(v["eta_total"]), " ".join("%s%+d" % (n[0], x) for n, x, _ in v["smart"]))
        self.put(y, 0, txt[:W - 14], v["health"])
        lab = v["label"]
        self.put(y, W - len(lab) - 1, lab, v["health"])

    def draw_detail(self, H, W):
        v = self.views[self.sel]
        st = v["st"]
        self.fill_row(0, "title")
        self.put(0, 0, " DETAIL  drive %d  %s  %s  %s  %s" % (self.sel + 1, st["serial"], st.get("model", ""), v["size"], v["label"]), "title")
        y = 1
        self.put(y, 1, "device %s   resumes %s   max temp %s C   health %s" % (
            st.get("by_id") or st.get("dev"), st.get("resumes", 0), _fmt_opt(st.get("temp_max")),
            (st.get("current") or {}).get("health", "?")))
        y += 1
        for p in (st.get("plan") or []) + ["verdict"]:
            ph = (st.get("phases") or {}).get(p, {"status": "pending"})
            dur = (ph["t_end"] - ph["t_start"]) if ph.get("t_end") and ph.get("t_start") else None
            col = {"done": "green", "failed": "red", "running": "cyan"}.get(ph.get("status"), "grey")
            self.put(y, 1, "%-11s %-8s %-8s %s" % (p, ph.get("status"), fmt_dur(dur) if dur is not None else "--",
                                                  ph.get("detail", "")[:W - 34]), col)
            y += 1
        self.put(y, 1, "%4s %-24s %10s %10s %6s" % ("ID", "SMART attribute", "baseline", "now", "delta"), "grey")
        y += 1
        for aid, name, b, f, d in smart_table(st):
            if y >= H - 3:
                break
            bad = d and aid in (5, 187, 196, 197, 198, 199)
            self.put(y, 1, "%4d %-24s %10s %10s %6s" % (aid, name, _fmt_opt(b), _fmt_opt(f), _fmt_opt(d)), "red" if bad else None)
            y += 1
        for r in st.get("fail_reasons") or []:
            if y < H - 2:
                self.put(y, 1, "FAIL: " + r, "red")
                y += 1
        self.fill_row(H - 1, "foot")
        self.put(H - 1, 0, " d/q/Esc back  l log  1-9 other drive", "foot")

    def draw_log(self, H, W):
        v = self.views[self.sel]
        path = os.path.join(self.run_dir, safe_name(v["st"]["serial"]), "worker.log")
        try:
            with open(path, "r", errors="replace") as fh:
                lines = fh.read().splitlines()[-2000:]
        except OSError:
            lines = ["(no log yet)"]
        rows = H - 2
        maxoff = max(0, len(lines) - rows)
        self.log_off = max(0, min(self.log_off, maxoff))
        start = maxoff - self.log_off
        self.fill_row(0, "title")
        self.put(0, 0, " LOG  drive %d  %s   (%d lines, %d from bottom)" % (self.sel + 1, v["st"]["serial"], len(lines), self.log_off), "title")
        for k, line in enumerate(lines[start:start + rows]):
            attr = "red" if ("FAIL" in line or "ERROR" in line) else "yellow" if ("WARN" in line or "HOT" in line) else None
            self.put(1 + k, 0, line[:W - 1], attr)
        self.fill_row(H - 1, "foot")
        self.put(H - 1, 0, " UP/DOWN/PgUp/PgDn scroll  l/q/Esc back  1-9 other drive", "foot")

    # ---- input loop -----------------------------------------------------------------------------
    def loop(self):
        self.scr.timeout(250)
        last = 0.0
        dirty = True
        while True:
            now = time.time()
            if now - last >= self.refresh or dirty:
                self.load()
                self.draw()
                last, dirty = now, False
            ch = self.scr.getch()
            if ch == -1:
                continue
            dirty = True
            H = self.scr.getmaxyx()[0]
            if ch == curses.KEY_RESIZE:
                curses.update_lines_cols() if hasattr(curses, "update_lines_cols") else None
            elif ch in (ord("q"), 27):
                if self.mode == "main":
                    return
                self.mode = "main"
            elif ch == ord("l"):
                self.mode = "main" if self.mode == "log" else "log"
                self.log_off = 0
            elif ch == ord("d"):
                self.mode = "main" if self.mode == "detail" else "detail"
            elif ch == ord("r"):
                self.scr.clear()
            elif ord("1") <= ch <= ord("9"):
                if ch - ord("1") < len(self.views):
                    self.sel = ch - ord("1")
            elif self.mode == "log":
                if ch == curses.KEY_UP:
                    self.log_off += 1
                elif ch == curses.KEY_DOWN:
                    self.log_off -= 1
                elif ch == curses.KEY_PPAGE:
                    self.log_off += H - 3
                elif ch == curses.KEY_NPAGE:
                    self.log_off -= H - 3
                elif ch == curses.KEY_HOME:
                    self.log_off = 10 ** 6
                elif ch == curses.KEY_END:
                    self.log_off = 0
            elif ch in (curses.KEY_UP, curses.KEY_LEFT):
                self.sel = max(0, self.sel - 1)
            elif ch in (curses.KEY_DOWN, curses.KEY_RIGHT, 9):
                self.sel = min(len(self.views) - 1, self.sel + 1)


def dashboard_main(run_dir, cfg):
    if not sys.stdout.isatty():
        return cmd_status(argparse.Namespace(run=run_dir), cfg)
    if cfg.b("display", "disable_blanking"):
        disable_blanking()
    os.environ.setdefault("ESCDELAY", "25")
    curses.wrapper(lambda scr: Dash(scr, run_dir, cfg).loop())
    print("Detached from the dashboard.  The tests are still running in the background.")
    print("Re-attach with:  burnin.sh attach     Text status:  burnin.sh status")
    return 0


def cmd_attach(args, cfg):
    run_dir = args.run or latest_run(log_dir_of(cfg))
    if not run_dir:
        die("no run found in %s - start one with: burnin.sh start" % log_dir_of(cfg))
    return dashboard_main(run_dir, cfg)


def cmd_report(args, cfg):
    run_dir = args.run or latest_run(log_dir_of(cfg))
    if not run_dir:
        die("no run found")
    build_reports(run_dir)
    print("Wrote %s/report.txt, report.md, report.html" % run_dir)
    if args.print:
        print(open(os.path.join(run_dir, "report.txt")).read())
    return 0


# --------------------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------------------
def build_parser():
    ap = argparse.ArgumentParser(prog="burnin", description="Destructive drive burn-in with a detachable dashboard.")
    ap.add_argument("--config", default=default_conf_path(), help="config file (default: burnin.conf next to the script)")
    ap.add_argument("--log-dir", help="override [paths] log_dir")
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("start", help="validate, confirm and start a new burn-in (then show the dashboard)")
    p.add_argument("--drives", help="comma list of by-id paths / serials (overrides the config)")
    p.add_argument("--auto", action="store_true", help="auto-detect candidate drives")
    p.add_argument("--mode", choices=("full", "quick"), help="override test.mode")
    p.add_argument("--dry-run", action="store_true", help="show what would run; touch nothing")
    p.add_argument("--yes", action="store_true", help="skip the final YES prompt (NOT the in-use serial prompts)")
    p.add_argument("--confirm-serial", action="append", help="pre-confirm an in-use drive by serial (scripting)")
    p.add_argument("--no-attach", action="store_true", help="start workers and return; do not open the dashboard")
    p.add_argument("--simulate", action="store_true", help="test mode: disks are plain files, SMART is faked")
    for name, hlp in (("attach", "open the dashboard on the running/last run"), ("status", "print a text status"),
                      ("resume", "restart workers for unfinished drives (after reboot/abort/crash)"),
                      ("abort", "stop the workers (state kept; 'resume' continues)"),
                      ("report", "(re)write report.txt/md/html"), ("list", "list disks and their safety status")):
        q = sub.add_parser(name, help=hlp)
        if name != "list":
            q.add_argument("--run", help="run directory (default: the newest)")
        if name == "resume":
            q.add_argument("--no-attach", action="store_true")
        if name == "abort":
            q.add_argument("--serial", help="only this drive")
        if name == "report":
            q.add_argument("--print", action="store_true")
    nt = sub.add_parser("notify-test", help="send a test alert to every configured backend")
    nt.add_argument("--event", default="test",
                    help="preview a specific event (fail, stall, temp_warn, temp_pause, temp_abort, crash, phase, pattern, finish, digest, test)")
    w = sub.add_parser("worker", help=argparse.SUPPRESS)
    w.add_argument("--run-dir", required=True)
    w.add_argument("--serial", required=True)
    ntr = sub.add_parser("notifier", help=argparse.SUPPRESS)
    ntr.add_argument("--run-dir", dest="run_dir")
    ntr.add_argument("--run")
    return ap


def main(argv=None):
    ap = build_parser()
    args = ap.parse_args(argv)
    if not args.cmd:
        ap.print_help()
        return 0
    if args.cmd == "worker":
        Worker(args.run_dir, args.serial).run()
        return 0
    if args.cmd == "notifier":
        # cfg is loaded inside NotifierProc from the run's conf_path (live [notify] / secrets).
        return cmd_notifier(args, None)
    overrides = {("paths", "log_dir"): args.log_dir} if args.log_dir else {}
    cfg = load_config(args.config, overrides)
    return {"start": cmd_start, "attach": cmd_attach, "status": cmd_status, "resume": cmd_resume,
            "abort": cmd_abort, "report": cmd_report, "list": cmd_list,
            "notify-test": cmd_notify_test}[args.cmd](args, cfg)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
