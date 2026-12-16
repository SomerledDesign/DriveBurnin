#!/usr/bin/env python3
"""ServerStatus flag-hook tests.  All work happens in a temporary flag directory;
nothing under /etc/serverstatus is touched."""
import os
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)
import burnin  # noqa: E402
from test_notify import cfg_with  # noqa: E402


def flags(cfg, *names):
    d = burnin._ss_flag_dir(cfg)
    return {n: os.path.isfile(os.path.join(d, n)) for n in names}


def read_flag(cfg, name):
    path = os.path.join(burnin._ss_flag_dir(cfg), name)
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


def write_foreign(cfg, name, body="someone-else\n"):
    path = os.path.join(burnin._ss_flag_dir(cfg), name)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(body)


def running(serial="A"):
    return {"serial": serial, "status": "running", "pid": os.getpid(),
            "t_updated": time.time(), "verdict": ""}


def passed(serial="A"):
    return {"serial": serial, "status": "passed", "pid": 0,
            "t_updated": time.time(), "verdict": "PASS"}


def failed(serial="A"):
    return {"serial": serial, "status": "failed", "pid": 0,
            "t_updated": time.time(), "verdict": "FAIL"}


def aborted(serial="A"):
    return {"serial": serial, "status": "aborted", "pid": 0,
            "t_updated": time.time(), "verdict": ""}


class ServerStatusHook(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="burnin-ss-")
        self.work = self.tmp.name
        self.flagdir = os.path.join(self.work, "flags")
        os.makedirs(self.flagdir)
        self.run_dir = os.path.join(self.work, "run-1")
        os.makedirs(self.run_dir)
        self.logs = []
        self.cfg, self.conf_path = cfg_with(
            self.work,
            serverstatus="yes",
            serverstatus_dir=self.flagdir,
            serverstatus_maintenance_flag="maintenance",
            serverstatus_fault_flag="",
        )

    def tearDown(self):
        self.tmp.cleanup()

    def sync(self, states, **kw):
        memo = kw.pop("memo", {})
        return burnin.sync_serverstatus(
            self.cfg, self.run_dir, states, log=self.logs.append, memo=memo, **kw)

    def test_disabled_is_noop(self):
        self.cfg.d["notify"]["serverstatus"] = "no"
        self.sync([running()])
        self.assertFalse(os.path.isfile(os.path.join(self.flagdir, "maintenance")))
        self.assertEqual(os.listdir(self.flagdir), [])

    def test_missing_dir_skips_quietly(self):
        missing = os.path.join(self.work, "no-such-dir")
        self.cfg.d["notify"]["serverstatus_dir"] = missing
        memo = {}
        self.assertIn("skip", self.sync([running()], memo=memo).lower())
        self.assertTrue(any("flag dir missing" in m for m in self.logs))
        # second call does not log again
        n = len(self.logs)
        self.sync([running()], memo=memo)
        self.assertEqual(len(self.logs), n)
        self.assertFalse(os.path.exists(missing))

    def test_running_sets_maintenance_with_marker(self):
        self.sync([running("A"), running("B")])
        self.assertTrue(flags(self.cfg, "maintenance")["maintenance"])
        body = read_flag(self.cfg, "maintenance")
        self.assertTrue(body.startswith("drive-burnin\n"))
        self.assertIn("run=run-1", body)
        self.assertFalse(os.path.isfile(os.path.join(self.flagdir, "identify")))
        self.assertEqual(burnin._ss_load_owned(self.run_dir), ["maintenance"])

    def test_idempotent_running(self):
        self.sync([running()])
        mtime = os.path.getmtime(os.path.join(self.flagdir, "maintenance"))
        time.sleep(0.05)
        self.sync([running()])
        self.assertTrue(flags(self.cfg, "maintenance")["maintenance"])
        # left in place, not rewritten unnecessarily is fine either way
        self.assertEqual(burnin._ss_load_owned(self.run_dir), ["maintenance"])

    def test_never_touches_identify(self):
        ident = os.path.join(self.flagdir, "identify")
        with open(ident, "w") as fh:
            fh.write("drive-burnin\npretend\n")  # even if it somehow had our marker
        self.sync([running()])
        self.assertTrue(os.path.isfile(ident))
        self.sync([passed()])
        self.assertTrue(os.path.isfile(ident), "identify must survive a pass/clear")
        self.assertNotIn("identify", burnin._ss_load_owned(self.run_dir))

    def test_refuses_identify_as_flag_name(self):
        self.cfg.d["notify"]["serverstatus_maintenance_flag"] = "identify"
        self.sync([running()])
        # must not create or own identify
        self.assertFalse(os.path.isfile(os.path.join(self.flagdir, "identify")))
        self.assertEqual(os.listdir(self.flagdir), [])
        self.assertTrue(any("refusing" in m for m in self.logs))

    def test_refuses_path_traversal_name(self):
        self.cfg.d["notify"]["serverstatus_maintenance_flag"] = "../outside"
        self.sync([running()])
        self.assertFalse(os.path.isfile(os.path.join(self.work, "outside")))
        self.assertEqual(os.listdir(self.flagdir), [])

    def test_foreign_maintenance_is_left_alone(self):
        write_foreign(self.cfg, "maintenance", "admin-window\n")
        self.sync([running()])
        self.assertEqual(read_flag(self.cfg, "maintenance"), "admin-window\n")
        self.assertEqual(burnin._ss_load_owned(self.run_dir), [])
        self.sync([passed()])
        self.assertTrue(os.path.isfile(os.path.join(self.flagdir, "maintenance")))
        self.assertEqual(read_flag(self.cfg, "maintenance"), "admin-window\n")

    def test_all_pass_clears_our_flags_only(self):
        ident = os.path.join(self.flagdir, "identify")
        with open(ident, "w") as fh:
            fh.write("locate-me\n")
        write_foreign(self.cfg, "unrelated", "leave-me\n")
        self.sync([running("A"), running("B")])
        self.assertTrue(flags(self.cfg, "maintenance")["maintenance"])
        self.sync([passed("A"), passed("B")])
        self.assertFalse(os.path.isfile(os.path.join(self.flagdir, "maintenance")))
        self.assertTrue(os.path.isfile(ident))
        self.assertEqual(read_flag(self.cfg, "unrelated"), "leave-me\n")
        self.assertEqual(burnin._ss_load_owned(self.run_dir), [])

    def test_fail_without_fault_flag_keeps_maintenance(self):
        self.sync([running("A"), running("B")])
        self.sync([failed("A"), running("B")])
        self.assertTrue(flags(self.cfg, "maintenance")["maintenance"])
        self.assertFalse(os.path.isfile(os.path.join(self.flagdir, "critical")))
        # all finished FAIL: still keep maintenance so the light is not healthy
        self.sync([failed("A"), failed("B")])
        self.assertTrue(flags(self.cfg, "maintenance")["maintenance"])
        self.assertTrue(read_flag(self.cfg, "maintenance").startswith("drive-burnin\n"))

    def test_fail_with_fault_flag_sets_critical(self):
        self.cfg.d["notify"]["serverstatus_fault_flag"] = "critical"
        self.sync([running("A"), running("B")])
        self.assertTrue(flags(self.cfg, "maintenance")["maintenance"])
        self.assertFalse(os.path.isfile(os.path.join(self.flagdir, "critical")))
        # mid-run fail: both flags (maintenance still in progress)
        self.sync([failed("A"), running("B")])
        self.assertTrue(flags(self.cfg, "maintenance")["maintenance"])
        self.assertTrue(os.path.isfile(os.path.join(self.flagdir, "critical")))
        self.assertTrue(read_flag(self.cfg, "critical").startswith("drive-burnin\n"))
        # all finished FAIL: drop our maintenance, keep fault
        self.sync([failed("A"), passed("B")])
        self.assertFalse(os.path.isfile(os.path.join(self.flagdir, "maintenance")))
        self.assertTrue(os.path.isfile(os.path.join(self.flagdir, "critical")))
        self.assertEqual(burnin._ss_load_owned(self.run_dir), ["critical"])

    def test_pass_clears_fault_flag_we_created(self):
        self.cfg.d["notify"]["serverstatus_fault_flag"] = "critical"
        self.sync([failed("A")])
        self.assertTrue(os.path.isfile(os.path.join(self.flagdir, "critical")))
        self.sync([passed("A")])
        self.assertFalse(os.path.isfile(os.path.join(self.flagdir, "critical")))
        self.assertFalse(os.path.isfile(os.path.join(self.flagdir, "maintenance")))

    def test_abort_clears_our_maintenance(self):
        self.sync([running("A"), running("B")])
        self.sync([aborted("A"), aborted("B")])
        self.assertFalse(os.path.isfile(os.path.join(self.flagdir, "maintenance")))

    def test_does_not_remove_flag_if_marker_replaced(self):
        self.sync([running()])
        write_foreign(self.cfg, "maintenance", "now-owned-by-admin\n")
        self.sync([passed()])
        self.assertTrue(os.path.isfile(os.path.join(self.flagdir, "maintenance")))
        self.assertEqual(read_flag(self.cfg, "maintenance"), "now-owned-by-admin\n")
        self.assertEqual(burnin._ss_load_owned(self.run_dir), [])

    def test_refuses_fault_name_identify(self):
        self.cfg.d["notify"]["serverstatus_fault_flag"] = "identify"
        ident = os.path.join(self.flagdir, "identify")
        with open(ident, "w") as fh:
            fh.write("keep\n")
        self.sync([failed()])
        # no identify rewrite; maintenance kept (no usable fault flag)
        with open(ident) as fh:
            self.assertEqual(fh.read(), "keep\n")
        self.assertTrue(flags(self.cfg, "maintenance")["maintenance"])

    def test_list_backends_and_probe(self):
        backends = burnin.list_backends(self.cfg, burnin.load_secrets(self.cfg))
        self.assertIn("serverstatus", backends)
        msg = burnin.probe_serverstatus(self.cfg)
        self.assertIn("writable", msg)
        self.assertIn("no fault flag configured", msg)
        # probe must not leave a flag or a writetest file
        leftover = [n for n in os.listdir(self.flagdir)
                    if n not in (".", "..")]
        self.assertEqual(leftover, [])

    def test_probe_missing_dir_is_skip_not_error(self):
        self.cfg.d["notify"]["serverstatus_dir"] = os.path.join(self.work, "absent")
        msg = burnin.probe_serverstatus(self.cfg)
        self.assertTrue(msg.startswith("skipped"))
        self.assertIn("not installed", msg)

    def test_notifier_needed_with_hook_only(self):
        # enabled=no, no other backends, serverstatus=yes still lists the backend
        self.cfg.d["notify"]["enabled"] = "no"
        self.assertFalse(burnin.notify_enabled(self.cfg))
        self.assertIn("serverstatus", burnin.list_backends(self.cfg, {}))

    def test_supervisor_tick_sets_and_clears(self):
        # Minimal run dir + notifier tick, no network.
        run = {"version": "1.2", "created": time.time(), "mode": "quick",
               "patterns": ["0xaa"], "phases": ["baseline"],
               "config": self.cfg.d, "conf_path": self.conf_path,
               "simulate": True,
               "drives": [{"serial": "A", "model": "TEST", "dev": "/dev/null", "size_bytes": 0}]}
        burnin.atomic_write_json(os.path.join(self.run_dir, "run.json"), run)
        ddir = os.path.join(self.run_dir, burnin.safe_name("A"))
        os.makedirs(ddir)
        burnin.atomic_write_json(os.path.join(ddir, "state.json"), running("A"))
        proc = burnin.NotifierProc(self.run_dir)
        proc.tick()
        self.assertTrue(os.path.isfile(os.path.join(self.flagdir, "maintenance")))
        burnin.atomic_write_json(os.path.join(ddir, "state.json"), passed("A"))
        # finish_sent short-circuits _maybe_finish after first final tick; flags still sync
        proc.tick()
        self.assertFalse(os.path.isfile(os.path.join(self.flagdir, "maintenance")))


if __name__ == "__main__":
    unittest.main(verbosity=2)
