#!/usr/bin/env python3
"""Simulated-run notification events (fail, pattern, stall, finish, kuma) against local fakes only."""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)
import burnin  # noqa: E402
from fakeserver import HTTPRecorder  # noqa: E402

BURNIN = [sys.executable, os.path.join(ROOT, "burnin.py")]
FAKE_BB = "%s %s" % (sys.executable, os.path.join(HERE, "fake_badblocks.py"))
FAKE_SMART = "%s %s" % (sys.executable, os.path.join(HERE, "fake_smartctl.py"))


def env_for(work, **extra):
    e = dict(os.environ)
    e["FAKE_SMART_DIR"] = os.path.join(work, "fake-smart")
    e["FAKE_LONG_S"], e["FAKE_SHORT_S"] = "4", "2"
    xlib = os.path.join(ROOT, "tools/x/usr/lib/x86_64-linux-gnu")
    if os.path.isdir(xlib):
        e["LD_LIBRARY_PATH"] = xlib + ":" + os.path.join(ROOT, "tools/x/lib/x86_64-linux-gnu") + ":" + e.get("LD_LIBRARY_PATH", "")
    e.update({k: str(v) for k, v in extra.items()})
    return e


class NotifyE2E(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="ne2e-")
        self.http = HTTPRecorder()
        self.conf = self._write_conf()
        for i in (1, 2):
            with open(os.path.join(self.work, "disk%d.img" % i), "wb") as fh:
                fh.truncate(32 * 1024 * 1024)

    def tearDown(self):
        # Stop anything we started.
        rd = os.path.join(self.work, "logs")
        if os.path.isdir(rd):
            cur = os.path.join(rd, "current")
            if os.path.exists(cur):
                burnin.stop_notifier(os.path.realpath(cur), wait=3)
                for st in burnin.load_states(os.path.realpath(cur)):
                    if st.get("pid") and burnin.pid_alive(st["pid"]):
                        try:
                            os.kill(int(st["pid"]), signal.SIGKILL)
                        except OSError:
                            pass
        self.http.stop()
        shutil.rmtree(self.work, ignore_errors=True)

    def _write_conf(self):
        import configparser
        cp = configparser.ConfigParser(interpolation=None)
        cp.optionxform = str
        cp.read(os.path.join(HERE, "sim.conf"))
        cp.set("paths", "log_dir", os.path.join(self.work, "logs"))
        if not cp.has_section("notify"):
            cp.add_section("notify")
        for k, v in {
            "enabled": "yes", "name": "Kitchen NAS", "hostname": "kitchen",
            "secrets": os.path.join(self.work, "notify.secrets"),
            "on_fail": "yes", "on_pattern": "yes", "on_phase": "no", "on_finish": "yes",
            "on_stall": "yes", "on_crash": "yes", "on_digest": "no",
            "on_temp_warn": "yes", "on_temp_pause": "yes", "on_temp_abort": "yes",
            "stall_minutes": "0.05", "poll_s": "1", "http_timeout_s": "3",
            "rate_limit_minutes": "0",
            "webhook": "yes", "kuma": "yes", "kuma_heartbeat_minutes": "0.02",
            "email": "no", "ntfy": "no", "pushover": "no", "telegram": "no",
            "discord": "no", "slack": "no", "ha": "no",
        }.items():
            cp.set("notify", k, v)
        path = os.path.join(self.work, "burnin.conf")
        with open(path, "w") as fh:
            cp.write(fh)
        with open(os.path.join(self.work, "notify.secrets"), "w") as fh:
            fh.write("webhook_url = %s/hook\nkuma_push_url = %s/api/push/kumatest\n" % (self.http.url, self.http.url))
        os.chmod(os.path.join(self.work, "notify.secrets"), 0o600)
        return path

    def _cli(self, args, env, check=True, timeout=120):
        cmd = BURNIN + ["--config", self.conf, "--log-dir", os.path.join(self.work, "logs")] + args
        res = subprocess.run(cmd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, universal_newlines=True, timeout=timeout)
        if check and res.returncode != 0:
            raise AssertionError("burnin %s failed:\n%s" % (args, res.stdout))
        return res.stdout

    def _run_dir(self):
        return os.path.realpath(os.path.join(self.work, "logs", "current"))

    def _states(self):
        rd = self._run_dir()
        run = json.load(open(os.path.join(rd, "run.json")))
        out = {}
        for d in run["drives"]:
            try:
                out[d["serial"]] = json.load(open(os.path.join(rd, d["serial"], "state.json")))
            except (OSError, ValueError):
                out[d["serial"]] = {}
        return out

    def _wait(self, cond, timeout=90, what="condition"):
        t0 = time.time()
        while time.time() - t0 < timeout:
            if cond():
                return True
            time.sleep(0.4)
        raise AssertionError("timed out waiting for " + what)

    def _events(self):
        ev = []
        for r in self.http.requests:
            if r["path"].startswith("/hook") and r.get("json"):
                ev.append(r["json"]["event"])
        return ev

    def test_fail_pattern_finish_and_kuma(self):
        disks = [os.path.join(self.work, "disk1.img"), os.path.join(self.work, "disk2.img")]
        env = env_for(self.work, BADBLOCKS=FAKE_BB, FAKE_BB_MBPS="25")
        out = self._cli(["start", "--simulate", "--yes", "--no-attach", "--mode", "quick",
                         "--drives", ",".join(disks)], env)
        self.assertIn("started notifier", out)
        self._wait(lambda: any(s.get("phase") == "badblocks" for s in self._states().values()),
                   what="badblocks")
        # Inject reallocations on disk 2 only.
        subprocess.run(FAKE_SMART.split() + ["--fake-set", disks[1], "attrs.realloc=5"], env=env, check=True)
        self._wait(lambda: all(s.get("status") in ("passed", "failed") for s in self._states().values()),
                   timeout=90, what="both drives to finish")
        # Give the notifier a couple of poll intervals to emit finish + kuma.
        t0 = time.time()
        while time.time() - t0 < 15 and "finish" not in self._events():
            time.sleep(0.4)
        ev = self._events()
        st = self._states()
        self.assertEqual(st["SIMDISK1"]["verdict"], "PASS", st["SIMDISK1"].get("fail_reasons"))
        self.assertEqual(st["SIMDISK2"]["verdict"], "FAIL")
        self.assertIn("fail", ev)
        self.assertIn("finish", ev)
        self.assertIn("pattern", ev)
        # Secrets must never appear in notifier.log
        nlog = open(os.path.join(self._run_dir(), "notify.log")).read()
        self.assertNotIn("kumatest", nlog)
        self.assertTrue(any("/api/push/" in r["path"] for r in self.http.requests))
        # run.json must not contain the push URL
        run = json.load(open(os.path.join(self._run_dir(), "run.json")))
        dumped = json.dumps(run)
        self.assertNotIn("kumatest", dumped)
        self.assertNotIn(self.http.url, dumped)

    def test_stall_then_resume(self):
        disks = [os.path.join(self.work, "disk1.img")]
        env = env_for(self.work, BADBLOCKS=FAKE_BB, FAKE_BB_MBPS="8")
        self._cli(["start", "--simulate", "--yes", "--no-attach", "--mode", "quick",
                   "--drives", disks[0]], env)
        self._wait(lambda: self._states()["SIMDISK1"].get("phase") == "badblocks", what="badblocks")
        time.sleep(1)
        pid = self._states()["SIMDISK1"]["pid"]
        os.kill(int(pid), signal.SIGKILL)
        t0 = time.time()
        while time.time() - t0 < 20 and "stall" not in self._events():
            time.sleep(0.4)
        self.assertIn("stall", self._events())
        # resume should finish
        self._cli(["resume", "--no-attach"], env)
        self._wait(lambda: self._states()["SIMDISK1"].get("status") in ("passed", "failed"),
                   timeout=90, what="finish after resume")
        t0 = time.time()
        while time.time() - t0 < 12 and "finish" not in self._events():
            time.sleep(0.4)
        self.assertEqual(self._states()["SIMDISK1"]["verdict"], "PASS")
        self.assertIn("finish", self._events())


if __name__ == "__main__":
    unittest.main(verbosity=2)
