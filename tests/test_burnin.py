#!/usr/bin/env python3
"""Unit tests for the parsers, pass/fail logic and disk-safety analysis (no disks needed).
Run:  python3 tests/test_burnin.py"""
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import burnin  # noqa: E402

CFG = burnin.load_config(None)


class SmartParsing(unittest.TestCase):
    OLD = """ID# ATTRIBUTE_NAME          FLAG     VALUE WORST THRESH TYPE      UPDATED  WHEN_FAILED RAW_VALUE
  5 Reallocated_Sector_Ct   0x0033   100   100   005    Pre-fail  Always       -       12
194 Temperature_Celsius     0x0002   171   171   000    Old_age   Always       -       35 (Min/Max 22/45)
197 Current_Pending_Sector  0x0022   100   100   000    Old_age   Always       -       3

"""
    NEW = """ID# ATTRIBUTE_NAME          FLAGS    VALUE WORST THRESH FAIL RAW_VALUE
  5 Reallocated_Sector_Ct   PO--CK   100   100   005    -    7
199 UDMA_CRC_Error_Count    -O-R--   200   200   000    -    2

"""

    def test_attr_layouts(self):
        a = burnin.Smart.parse_attrs(self.OLD)
        self.assertEqual((a[5]["raw"], a[194]["raw"], a[197]["raw"]), (12, 35, 3))
        b = burnin.Smart.parse_attrs(self.NEW)
        self.assertEqual((b[5]["raw"], b[199]["raw"]), (7, 2))

    def test_selftest_status(self):
        t = "Self-test execution status:      ( 249)\tSelf-test routine in progress...\n\t\t\t\t\t90% of test remaining.\n"
        s = burnin.Smart.parse_selftest_status(t)
        self.assertTrue(s["in_progress"])
        self.assertEqual(s["remaining_pct"], 90)
        idle = "Self-test execution status:      (   0)\tThe previous self-test routine completed\n"
        self.assertFalse(burnin.Smart.parse_selftest_status(idle)["in_progress"])

    def test_selftest_log(self):
        t = ("# 1  Extended offline    Completed: read failure       90%     12345         123456\n"
             "# 2  Short offline       Completed without error       00%     12000         -\n"
             "# 3  Extended offline    Self-test routine in progress 40%     12000         -\n")
        log = burnin.Smart.parse_selftest_log(t)
        self.assertEqual(len(log), 3)
        self.assertEqual(log[0]["status"], "Completed: read failure")
        self.assertEqual(log[1]["status"], "Completed without error")
        self.assertTrue(log[2]["status"].startswith("Self-test routine in progress"))

    def test_health_and_polling(self):
        self.assertEqual(burnin.Smart.parse_health("SMART overall-health self-assessment test result: FAILED!"), "FAILED")
        p = burnin.Smart.parse_polling_minutes("Short self-test routine \nrecommended polling time: \t (   2) minutes.\n"
                                               "Extended self-test routine\nrecommended polling time: \t (1514) minutes.\n")
        self.assertEqual(p, {"short": 120, "long": 90840})


class BadblocksParsing(unittest.TestCase):
    def feed_all(self, data, chunk):
        p = burnin.BadblocksParser()
        ev = []
        for i in range(0, len(data), chunk):
            ev += p.feed(data[i:i + chunk])
        return ev + p.flush()

    def test_real_output_any_chunking(self):
        with open(os.path.join(HERE, "fixtures", "badblocks_real.bin"), "rb") as fh:
            data = fh.read()
        for chunk in (1, 7, 64, 100000):
            ev = self.feed_all(data, chunk)
            ios = [e[1] for e in ev if e[0] == "io"]
            self.assertEqual(ios, ["write", "read"], chunk)
            prog = [e for e in ev if e[0] == "progress"]
            self.assertTrue(len(prog) >= 3 and prog[0][1] == 0.0)   # badblocks only prints when the % changes
            done = [e for e in ev if e[0] == "done"]
            self.assertEqual(done, [("done", (0, 0, 0))])

    def test_errors(self):
        data = (b"Testing with pattern 0xaa:  10.00% done, 1:02 elapsed. (0/0/0 errors)\x08\x08\x08\n"
                b"1234\n"
                b"Reading and comparing:  45.50% done, 1:02:03 elapsed. (2/1/3 errors)\x08\x08\x08"
                b"Pass completed, 6 bad blocks found. (2/1/3 errors)\n")
        ev = self.feed_all(data, 13)
        self.assertIn(("progress", 45.5, (2, 1, 3)), ev)
        self.assertIn(("text", "1234"), ev)
        self.assertEqual([e for e in ev if e[0] == "done"], [("done", (2, 1, 3))])


class Criteria(unittest.TestCase):
    def mk(self, **kw):
        d = burnin.compute_delta(None, None)
        d.update(kw)
        return d

    def bb(self, r=0, w=0, c=0):
        return {"read": r, "write": w, "corrupt": c}

    def test_clean_passes(self):
        self.assertEqual(burnin.evaluate(CFG, self.mk(), self.bb(), "PASSED", True), [])

    def test_each_counter_fails(self):
        for key in ("realloc", "pending", "offline", "crc", "reported"):
            why = burnin.evaluate(CFG, self.mk(**{key: 1}), self.bb(), "PASSED", False)
            self.assertEqual(len(why), 1, key)
        self.assertEqual(len(burnin.evaluate(CFG, self.mk(), self.bb(r=1), "PASSED", False)), 1)
        self.assertEqual(len(burnin.evaluate(CFG, self.mk(), self.bb(), "FAILED", False)), 1)
        self.assertEqual(len(burnin.evaluate(CFG, self.mk(pending_abs=2), self.bb(), "PASSED", True)), 1)

    def test_tolerances(self):
        cfg = burnin.load_config(None, {("criteria", "max_new_reallocated"): "2", ("criteria", "max_badblocks_errors"): "-1"})
        self.assertEqual(burnin.evaluate(cfg, self.mk(realloc=2), self.bb(c=50), "PASSED", True), [])
        self.assertEqual(len(burnin.evaluate(cfg, self.mk(realloc=3), self.bb(), "PASSED", True)), 1)


class Safety(unittest.TestCase):
    def setUp(self):
        with open(os.path.join(HERE, "fixtures", "lsblk_box.json")) as fh:
            self.js = json.load(fh)
        self.ctx = {"zpools": {"tank": {"/dev/sdf1"}}, "root_pool": None, "pvs": {}, "mdstat": "", "swaps": ""}

    def insp(self, path):
        return burnin.inspect_disk(path, self.js, self.ctx)

    def test_boot_disk_is_hard_refused(self):
        r = self.insp("/dev/sda")
        self.assertTrue(r["hard"])

    def test_blank_disk_ok(self):
        r = self.insp("/dev/sdb")
        self.assertIsNone(r["hard"])
        self.assertEqual(r["flags"], [])

    def test_zfs_member_flagged(self):
        r = self.insp("/dev/sdc")
        self.assertTrue(any("zfs_member" in f for f in r["flags"]))
        self.assertTrue(any("partition" in f for f in r["flags"]))

    def test_mounted_flagged(self):
        r = self.insp("/dev/sdd")
        self.assertTrue(r["mounted"])

    def test_raid_signature_flagged(self):
        r = self.insp("/dev/sde")
        self.assertTrue(any("linux_raid_member" in f for f in r["flags"]))

    def test_zpool_membership(self):
        self.ctx["zpools"]["tank"] = {"/dev/sdb"}
        self.assertTrue(self.insp("/dev/sdb")["zpool"])

    def test_root_zfs_pool_is_hard(self):
        self.ctx["zpools"]["rpool"] = {"/dev/sdb"}
        self.ctx["root_pool"] = "rpool"
        self.assertTrue(self.insp("/dev/sdb")["hard"])

    def test_partition_is_not_a_disk(self):
        r = self.insp("/dev/sdb1")
        self.assertTrue(r["flags"])  # "not found as a whole disk"

    def test_auto_detect_never_picks_boot_or_used(self):
        os.environ["LSBLK_JSON"] = os.path.join(HERE, "fixtures", "lsblk_box.json")
        os.environ["BURNIN_NO_SYSCTX"] = "1"
        try:
            cands, skipped = burnin.auto_detect(CFG)
        finally:
            del os.environ["LSBLK_JSON"], os.environ["BURNIN_NO_SYSCTX"]
        self.assertEqual([c["serial"] for c in cands], ["NEWDRIVE0001"])
        self.assertTrue(any("ROOTSSD001" in s[0] for s in skipped))


class Formatting(unittest.TestCase):
    def test_dur(self):
        self.assertEqual(burnin.fmt_dur(45), "45s")
        self.assertEqual(burnin.fmt_dur(125), "2m05s")
        self.assertEqual(burnin.fmt_dur(3 * 3600 + 7 * 60), "3h07m")
        self.assertEqual(burnin.fmt_dur(5 * 86400 + 3 * 3600), "5d03h")

    def test_estimates_16tb(self):
        est, total = burnin.estimate(CFG, 16000900661248, burnin.ALL_PHASES, ["a"] * 4, 230)
        self.assertAlmostEqual(total / 86400.0, 8.0, delta=0.2)   # ~8 days full at 230 MB/s


if __name__ == "__main__":
    unittest.main(verbosity=2)
