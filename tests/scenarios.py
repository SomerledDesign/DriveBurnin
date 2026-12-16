#!/usr/bin/env python3
"""
End-to-end scenarios on the box WITHOUT real disks:
  * "disks" are sparse files, SMART is tests/fake_smartctl.py,
  * badblocks is the REAL one (e2fsprogs) for the happy path and tests/fake_badblocks.py
    (paced, with error injection) for the slow / failure scenarios.
Run:  python3 tests/scenarios.py [name ...]        (needs python3; real badblocks optional)
"""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
BURNIN = [sys.executable, os.path.join(ROOT, "burnin.py")]
FAKE_BB = "%s %s" % (sys.executable, os.path.join(HERE, "fake_badblocks.py"))
REAL_BB = os.environ.get("BADBLOCKS") or shutil.which("badblocks") or os.path.join(ROOT, "tools/x/usr/sbin/badblocks")
FAKE_SMART = "%s %s" % (sys.executable, os.path.join(HERE, "fake_smartctl.py"))
RESULTS = []


def env_for(work, **extra):
    e = dict(os.environ)
    e["FAKE_SMART_DIR"] = os.path.join(work, "fake-smart")
    e["FAKE_LONG_S"], e["FAKE_SHORT_S"] = "6", "2"
    xlib = os.path.join(ROOT, "tools/x/usr/lib/x86_64-linux-gnu")
    if os.path.isdir(xlib):
        e["LD_LIBRARY_PATH"] = xlib + ":" + os.path.join(ROOT, "tools/x/lib/x86_64-linux-gnu") + ":" + e.get("LD_LIBRARY_PATH", "")
    e.update({k: str(v) for k, v in extra.items()})
    return e


def make_disks(work, n, mb=64):
    paths = []
    for i in range(1, n + 1):
        p = os.path.join(work, "disk%d.img" % i)
        with open(p, "wb") as fh:
            fh.truncate(mb * 1024 * 1024)
        paths.append(p)
    return paths


def cli(work, args, env, check=True):
    cmd = BURNIN + ["--config", os.path.join(HERE, "sim.conf"), "--log-dir", os.path.join(work, "logs")] + args
    res = subprocess.run(cmd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         universal_newlines=True, timeout=120)
    if check and res.returncode != 0:
        raise AssertionError("burnin %s failed:\n%s" % (" ".join(args), res.stdout))
    return res.stdout


def run_dir(work):
    return os.path.realpath(os.path.join(work, "logs", "current"))


def states(work):
    rd = run_dir(work)
    run = json.load(open(os.path.join(rd, "run.json")))
    out = {}
    for d in run["drives"]:
        try:
            out[d["serial"]] = json.load(open(os.path.join(rd, d["serial"], "state.json")))
        except (OSError, ValueError):
            out[d["serial"]] = {}
    return out


def wait_for(cond, timeout=120, what="condition"):
    t0 = time.time()
    while time.time() - t0 < timeout:
        v = cond()
        if v:
            return v
        time.sleep(0.4)
    raise AssertionError("timed out waiting for " + what)


def all_final(work):
    return lambda: all(s.get("status") in ("passed", "failed") for s in states(work).values())


def log_text(work, serial):
    return open(os.path.join(run_dir(work), serial, "worker.log")).read()


def conf_with(work, name, **sections):
    """Copy sim.conf, overriding keys:  conf_with(work, 'x.conf', test={'fail_fast': 'no'})"""
    import configparser
    cp = configparser.ConfigParser(inline_comment_prefixes=("#",), interpolation=None)
    cp.read(os.path.join(HERE, "sim.conf"))
    for sec, kv in sections.items():
        if not cp.has_section(sec):
            cp.add_section(sec)
        for k, v in kv.items():
            cp.set(sec, k, v)
    path = os.path.join(work, name)
    with open(path, "w") as fh:
        cp.write(fh)
    return path


def scenario(fn):
    def wrapper(selected):
        if selected and fn.__name__ not in selected:
            return
        work = tempfile.mkdtemp(prefix="burnin-sc-", dir="/tmp")
        t0 = time.time()
        try:
            fn(work)
            RESULTS.append((fn.__name__, "PASS", time.time() - t0, ""))
        except Exception as exc:  # noqa
            RESULTS.append((fn.__name__, "FAIL", time.time() - t0, str(exc)[:600]))
        finally:
            for st in (states(work).values() if os.path.exists(os.path.join(work, "logs", "current")) else []):
                if st.get("pid"):
                    try:
                        os.kill(int(st["pid"]), signal.SIGKILL)
                    except OSError:
                        pass
            if not os.environ.get("KEEP"):
                shutil.rmtree(work, ignore_errors=True)
    wrapper.__name__ = fn.__name__
    return wrapper


def start(work, disks, extra=None, **env):
    e = env_for(work, **env)
    out = cli(work, ["start", "--simulate", "--yes", "--no-attach", "--drives", ",".join(disks)] + (extra or []), e)
    return e, out


@scenario
def s1_pass_real_badblocks_parallel(work):
    """Two drives in parallel, real badblocks on files, all phases -> both PASS + reports written."""
    d = make_disks(work, 2)
    e, _ = start(work, d, BADBLOCKS=REAL_BB)
    wait_for(all_final(work), 90, "both drives to finish")
    st = states(work)
    assert all(s["verdict"] == "PASS" for s in st.values()), st
    rd = run_dir(work)
    for f in ("report.txt", "report.md", "report.html"):
        assert os.path.getsize(os.path.join(rd, f)) > 500, f
    for s in st.values():
        assert all(p["status"] == "done" for p in s["phases"].values())
        assert os.path.exists(os.path.join(rd, s["serial"], "smart-baseline.txt"))
        assert os.path.exists(os.path.join(rd, s["serial"], "smart-final.txt"))


@scenario
def s2_one_drive_fails_other_unaffected(work):
    """A reallocated sector appears on drive 2 mid-badblocks -> drive 2 FAIL (fail-fast), drive 1 still PASS."""
    d = make_disks(work, 2)
    e, _ = start(work, d, BADBLOCKS=FAKE_BB, FAKE_BB_MBPS=20)
    wait_for(lambda: all(s.get("phase") == "badblocks" for s in states(work).values()), 60, "badblocks phase")
    subprocess.run(FAKE_SMART.split() + ["--fake-set", d[1], "attrs.realloc=4"], env=e, check=True)
    wait_for(all_final(work), 90, "finish")
    st = states(work)
    assert st["SIMDISK1"]["verdict"] == "PASS", st["SIMDISK1"]["fail_reasons"]
    assert st["SIMDISK2"]["verdict"] == "FAIL"
    assert any("Reallocated" in r for r in st["SIMDISK2"]["fail_reasons"]), st["SIMDISK2"]["fail_reasons"]
    assert st["SIMDISK2"]["phases"]["final_long"]["status"] == "pending"   # fail-fast skipped it


@scenario
def s3_badblocks_errors_fail(work):
    """badblocks reports 2 read errors in the 0x00 read sweep -> FAIL, counters parsed."""
    d = make_disks(work, 1)
    e, _ = start(work, d, BADBLOCKS=FAKE_BB, FAKE_BB_MBPS=40, FAKE_BB_ERRORS="0x00:read:40:2")
    wait_for(all_final(work), 90, "finish")
    s = states(work)["SIMDISK1"]
    assert s["verdict"] == "FAIL" and s["bb"]["read"] == 2, (s["verdict"], s["bb"])
    assert any("badblocks errors" in r for r in s["fail_reasons"])


@scenario
def s4_fail_fast_off_runs_all_phases(work):
    """With fail_fast=no a CRC error is recorded but every phase still runs; final verdict FAIL."""
    d = make_disks(work, 1)
    conf = conf_with(work, "ff.conf", test={"fail_fast": "no"})
    e = env_for(work, BADBLOCKS=REAL_BB)
    subprocess.run(FAKE_SMART.split() + ["--fake-set", d[0], "attrs.crc=3"], env=e, check=True)
    cmd = BURNIN + ["--config", conf, "--log-dir", os.path.join(work, "logs"), "start", "--simulate", "--yes",
                    "--no-attach", "--drives", d[0]]
    subprocess.run(cmd, env=e, check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
    time.sleep(2)
    subprocess.run(FAKE_SMART.split() + ["--fake-set", d[0], "attrs.crc=9"], env=e, check=True)
    wait_for(all_final(work), 90, "finish")
    s = states(work)["SIMDISK1"]
    assert s["verdict"] == "FAIL" and any("UDMA_CRC" in r for r in s["fail_reasons"]), s["fail_reasons"]
    assert all(p["status"] == "done" for p in s["phases"].values()), "all phases should run with fail_fast=no"


@scenario
def s5_resume_after_kill_mid_badblocks(work):
    """kill -9 the worker during pattern 2/3 (like a power cut) -> STALLED -> resume skips pattern 1 -> PASS."""
    d = make_disks(work, 1)
    e, _ = start(work, d, ["--mode", "full"], BADBLOCKS=FAKE_BB, FAKE_BB_MBPS=24)
    wait_for(lambda: states(work)["SIMDISK1"].get("pat_idx", 0) >= 1 and states(work)["SIMDISK1"].get("io") == "read",
             90, "pattern 2 read sweep")
    pid = states(work)["SIMDISK1"]["pid"]
    os.kill(pid, signal.SIGKILL)
    time.sleep(1.5)
    out = cli(work, ["status"], e)
    assert "STALLED" in out, out
    out = cli(work, ["resume", "--no-attach"], e)
    assert "resuming at phase 'badblocks'" in out, out
    wait_for(all_final(work), 150, "finish after resume")
    s = states(work)["SIMDISK1"]
    assert s["verdict"] == "PASS" and s["resumes"] == 1, (s["verdict"], s["resumes"])
    log = log_text(work, "SIMDISK1")
    assert log.count("badblocks pattern 1/4") == 1, "pattern 1 must not be repeated"
    assert log.count("badblocks pattern 2/4") == 2, "pattern 2 restarts from its beginning"
    assert s["baseline"] is not None and "baseline saved" in log and log.count("baseline saved") == 1


@scenario
def s6_resume_reattaches_running_selftest(work):
    """Worker killed during the long self-test: on resume it re-attaches (drive's test still running)."""
    d = make_disks(work, 1)
    e, _ = start(work, d, BADBLOCKS=REAL_BB, FAKE_LONG_S=25)
    wait_for(lambda: states(work)["SIMDISK1"].get("phase") == "long" and states(work)["SIMDISK1"]["phases"]["long"].get("selftest_started"),
             30, "long test running")
    time.sleep(2)
    os.kill(states(work)["SIMDISK1"]["pid"], signal.SIGKILL)
    time.sleep(1)
    cli(work, ["resume", "--no-attach"], e)
    wait_for(all_final(work), 120, "finish")
    assert "re-attaching to long self-test" in log_text(work, "SIMDISK1")
    assert states(work)["SIMDISK1"]["verdict"] == "PASS"


@scenario
def s7_thermal_pause_and_resume(work):
    """Drive hits 62 C during badblocks -> badblocks SIGSTOPped, status PAUSED; at 40 C it continues; PASS."""
    d = make_disks(work, 1)
    e, _ = start(work, d, BADBLOCKS=FAKE_BB, FAKE_BB_MBPS=16)
    wait_for(lambda: states(work)["SIMDISK1"].get("phase") == "badblocks", 60, "badblocks")
    subprocess.run(FAKE_SMART.split() + ["--fake-set", d[0], "attrs.temp=62"], env=e, check=True)
    wait_for(lambda: states(work)["SIMDISK1"]["status"] == "paused", 30, "paused")
    p1 = states(work)["SIMDISK1"]["phase_frac"]
    time.sleep(6)
    p2 = states(work)["SIMDISK1"]["phase_frac"]
    assert abs(p2 - p1) < 0.02, "no progress while paused (%s -> %s)" % (p1, p2)
    subprocess.run(FAKE_SMART.split() + ["--fake-set", d[0], "attrs.temp=40"], env=e, check=True)
    wait_for(all_final(work), 120, "finish")
    s = states(work)["SIMDISK1"]
    assert s["verdict"] == "PASS" and s["temp_max"] >= 62
    assert "TOO HOT" in log_text(work, "SIMDISK1") and "cooled to" in log_text(work, "SIMDISK1")


@scenario
def s8_temperature_abort_action(work):
    """action = abort: >= abort_c fails the drive straight away."""
    d = make_disks(work, 1)
    conf = conf_with(work, "t.conf", temperature={"action": "abort"})
    e = env_for(work, BADBLOCKS=FAKE_BB, FAKE_BB_MBPS=16)
    cmd = BURNIN + ["--config", conf, "--log-dir", os.path.join(work, "logs"), "start", "--simulate", "--yes",
                    "--no-attach", "--drives", d[0]]
    subprocess.run(cmd, env=e, check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
    wait_for(lambda: states(work)["SIMDISK1"].get("phase") == "badblocks", 60, "badblocks")
    subprocess.run(FAKE_SMART.split() + ["--fake-set", d[0], "attrs.temp=63"], env=e, check=True)
    wait_for(all_final(work), 60, "finish")
    s = states(work)["SIMDISK1"]
    assert s["verdict"] == "FAIL" and any("temperature" in r for r in s["fail_reasons"]), s["fail_reasons"]


@scenario
def s9_abort_then_resume(work):
    """burnin abort -> workers stop (children too), status ABORTED; resume finishes the run."""
    d = make_disks(work, 2)
    e, _ = start(work, d, BADBLOCKS=FAKE_BB, FAKE_BB_MBPS=16)
    wait_for(lambda: all(s.get("phase") == "badblocks" for s in states(work).values()), 60, "badblocks")
    cli(work, ["abort"], e)
    wait_for(lambda: all(s.get("status") == "aborted" for s in states(work).values()), 30, "aborted")
    leftovers = subprocess.run(["pgrep", "-f", "fake_badblocks.py.*" + work], stdout=subprocess.PIPE, universal_newlines=True).stdout.strip()
    assert not leftovers, "badblocks children still running: " + leftovers
    cli(work, ["resume", "--no-attach"], e)
    wait_for(all_final(work), 150, "finish")
    assert all(s["verdict"] == "PASS" for s in states(work).values())


@scenario
def s10_selftest_failure(work):
    """The drive's extended test ends with 'read failure' -> FAIL, badblocks never started."""
    d = make_disks(work, 1)
    e = env_for(work, BADBLOCKS=REAL_BB)
    subprocess.run(FAKE_SMART.split() + ["--fake-set", d[0], "fail_next=read_failure"], env=e, check=True)
    cli(work, ["start", "--simulate", "--yes", "--no-attach", "--drives", d[0]], e)
    wait_for(all_final(work), 60, "finish")
    s = states(work)["SIMDISK1"]
    assert s["verdict"] == "FAIL" and s["phases"]["badblocks"]["status"] == "pending", s["phases"]
    assert any("read failure" in r for r in s["fail_reasons"]), s["fail_reasons"]


@scenario
def s11_safety_prompts_non_simulated(work):
    """Real (non-simulated) code path with a canned lsblk: system disk refused, in-use disk skipped unless its
    serial is confirmed, blank disk accepted."""
    d = make_disks(work, 4)
    mk = lambda name, path, serial, extra=None: dict({"name": name, "path": path, "type": "disk", "serial": serial,
                                                      "model": "WUH721816ALE6L4", "size": 64 * 1024 * 1024, "rota": True,
                                                      "mountpoints": [None]}, **(extra or {}))
    lsblk = {"blockdevices": [
        mk("disk1.img", d[0], "SIMDISK1"),
        mk("disk2.img", d[1], "SIMDISK2", {"pttype": "gpt", "children": [{"name": "p1", "path": "/dev/zz1", "type": "part", "fstype": "zfs_member", "mountpoints": [None]}]}),
        mk("disk3.img", d[2], "SIMDISK3", {"children": [{"name": "p1", "path": "/dev/zz2", "type": "part", "fstype": "ext4", "mountpoints": ["/boot"]}]}),
        mk("disk4.img", d[3], "SIMDISK4", {"children": [{"name": "p1", "path": "/dev/zz3", "type": "part", "fstype": "ext4", "mountpoints": ["/data"]}]}),
    ]}
    lj = os.path.join(work, "lsblk.json")
    json.dump(lsblk, open(lj, "w"))
    e = env_for(work, LSBLK_JSON=lj, BURNIN_NO_SYSCTX=1, BURNIN_ALLOW_NONROOT=1, SMARTCTL=FAKE_SMART, BADBLOCKS=REAL_BB)
    out = cli(work, ["start", "--yes", "--no-attach", "--drives", "SIMDISK1,SIMDISK2,SIMDISK3,SIMDISK4",
                     "--confirm-serial", "SIMDISK2"], e)
    assert "REFUSED" in out and "SIMDISK3" in out and "running system" in out, out
    assert "SIMDISK4" in out and "not confirmed" in out, out
    rd = run_dir(work)
    serials = sorted(x["serial"] for x in json.load(open(os.path.join(rd, "run.json")))["drives"])
    assert serials == ["SIMDISK1", "SIMDISK2"], serials
    wait_for(all_final(work), 120, "finish")
    assert all(s["verdict"] == "PASS" for s in states(work).values()), [s["fail_reasons"] for s in states(work).values()]
    # no terminal and no --yes: must refuse to start rather than hang
    out = cli(work, ["abort"], e, check=False)
    res = subprocess.run(BURNIN + ["--config", os.path.join(HERE, "sim.conf"), "--log-dir", os.path.join(work, "logs2"),
                                   "start", "--no-attach", "--drives", "SIMDISK1"], env=e, stdin=subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
    assert res.returncode != 0 and "--yes" in res.stdout, res.stdout


@scenario
def s12_dry_run_touches_nothing(work):
    d = make_disks(work, 2)
    e = env_for(work)
    out = cli(work, ["start", "--simulate", "--dry-run", "--drives", ",".join(d)], e)
    assert "DRY RUN" in out and "badblocks" in out
    assert not os.path.exists(os.path.join(work, "logs", "current"))


if __name__ == "__main__":
    sel = set(sys.argv[1:])
    for fn in (s1_pass_real_badblocks_parallel, s2_one_drive_fails_other_unaffected, s3_badblocks_errors_fail,
               s4_fail_fast_off_runs_all_phases, s5_resume_after_kill_mid_badblocks,
               s6_resume_reattaches_running_selftest, s7_thermal_pause_and_resume, s8_temperature_abort_action,
               s9_abort_then_resume, s10_selftest_failure, s11_safety_prompts_non_simulated, s12_dry_run_touches_nothing):
        fn(sel)
    print()
    for name, res, secs, msg in RESULTS:
        print("%-45s %s  (%.0fs)  %s" % (name, res, secs, ("\n    " + msg) if msg else ""))
    sys.exit(0 if all(r[1] == "PASS" for r in RESULTS) else 1)
