#!/usr/bin/env python3
"""Unit tests for message formatting, redaction, rate limiting, retry queueing, and
each notification backend talking only to local fake HTTP/SMTP servers."""
import os
import sys
import subprocess
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)
import burnin  # noqa: E402
from fakeserver import HTTPRecorder, SMTPRecorder  # noqa: E402


def cfg_with(work, **notify):
    path = os.path.join(work, "burnin.conf")
    with open(os.path.join(ROOT, "burnin.conf")) as fh:
        raw = fh.read()
    with open(path, "w") as fh:
        fh.write(raw)
    c = burnin.load_config(path)
    c.d["notify"]["enabled"] = "yes"
    c.d["notify"]["name"] = "Kitchen NAS"
    c.d["notify"]["hostname"] = "kitchen"
    c.d["notify"]["secrets"] = os.path.join(work, "notify.secrets")
    c.d["notify"]["http_timeout_s"] = "3"
    for k, v in notify.items():
        c.d["notify"][k] = str(v)
    # Rewrite [notify] so NotifierProc, which reloads the file, sees the same values.
    # Secrets stay in notify.secrets, not in the conf.
    import configparser
    cp = configparser.ConfigParser(interpolation=None)
    cp.optionxform = str
    cp.read(path)
    if not cp.has_section("notify"):
        cp.add_section("notify")
    secretish = set(burnin.NOTIFY_SECRET_KEYS) | {"smtp_password"}
    for k, v in c.d["notify"].items():
        if k not in secretish:
            cp.set("notify", k, str(v))
    with open(path, "w") as fh:
        cp.write(fh)
    sec = []
    for k, v in list(notify.items()) + [("secrets_marker", "")]:
        if k in secretish or k in ("ntfy_url", "telegram_chat_id"):
            if k == "secrets_marker":
                continue
            sec.append("%s = %s" % (k, v))
    if sec:
        sp = os.path.join(work, "notify.secrets")
        with open(sp, "w") as fh:
            fh.write("\n".join(sec) + "\n")
        os.chmod(sp, 0o600)
    # Reload so Cfg matches the file.
    c = burnin.load_config(path)
    return c, path


class Redaction(unittest.TestCase):
    def test_url_parts(self):
        s = burnin.redact("https://user:p@ss@host/api/push/KUMASECRET?token=abc&status=up")
        self.assertNotIn("p@ss", s)  # may already be split; password redacted
        self.assertNotIn("KUMASECRET", s)
        self.assertIn("token=<redacted>", s)
        self.assertIn("api/push/<redacted>", s)

    def test_telegram_and_ha_and_auth(self):
        self.assertNotIn("SECRETBOT", burnin.redact(
            "https://api.telegram.org/bot123456789:SECRETBOTTOKEN/sendMessage"))
        self.assertNotIn("hooksecret", burnin.redact(
            "http://ha.local:8123/api/webhook/hooksecret"))
        self.assertIn("Bearer <redacted>", burnin.redact("Authorization: Bearer aabbccdd"))

    def test_ntfy_topic(self):
        self.assertNotIn("myprivate-topic-name", burnin.redact("https://ntfy.sh/myprivate-topic-name"))


class Formatting(unittest.TestCase):
    def setUp(self):
        self.cfg = burnin.load_config(os.path.join(ROOT, "burnin.conf"))
        self.cfg.d["notify"]["name"] = "Kitchen NAS"
        self.cfg.d["notify"]["hostname"] = "kitchen"

    def test_fail_is_short_and_high_priority(self):
        t, b, p = burnin.format_event(self.cfg, "fail", {
            "serial": "2PJ7X9KD", "reasons": ["Reallocated_Sector_Ct increased by 8 (allowed 0)"],
            "temp": 41, "overall": 0.43, "eta": "3d13h", "size": "16.0 TB"})
        self.assertEqual(p, "high")
        self.assertIn("Kitchen NAS", t)
        self.assertIn("2PJ7X9KD", t)
        self.assertIn("FAILED", b)
        self.assertIn("Reallocated_Sector_Ct", b)
        self.assertIn("41C", b)
        self.assertIn("43%", b)
        self.assertIn("host kitchen", b)
        self.assertLess(len(b), 500)

    def test_digest_and_finish_list_drives(self):
        lines = ["2PJ7  RUNNING  62%  ETA 4d  41C", "2PJ8  FAIL  10%  - realloc +8"]
        t, b, p = burnin.format_event(self.cfg, "digest", {"summary_lines": lines})
        self.assertEqual(p, "normal")
        self.assertIn("2PJ7", b)
        self.assertIn("2PJ8", b)
        t, b, p = burnin.format_event(self.cfg, "finish", {"summary_lines": lines, "report": "/tmp/report.txt"})
        self.assertIn("Report:", b)

    def test_event_toggles(self):
        self.cfg.d["notify"]["on_phase"] = "no"
        self.assertFalse(burnin.event_allowed(self.cfg, "phase"))
        self.assertTrue(burnin.event_allowed(self.cfg, "fail"))
        self.assertTrue(burnin.event_allowed(self.cfg, "test"))


class RateAndQueue(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="nrate-")
        self.clock = [1000.0]
        self.cfg, _ = cfg_with(self.work, rate_limit_minutes="30")
        self.n = burnin.Notifier(self.cfg, self.work, now=lambda: self.clock[0])

    def tearDown(self):
        import shutil
        shutil.rmtree(self.work, ignore_errors=True)

    def test_rate_limit_temp_warn(self):
        self.assertTrue(self.n.rate_ok("temp_warn", "S1"))
        self.n.rate_touch("temp_warn", "S1")
        self.assertFalse(self.n.rate_ok("temp_warn", "S1"))
        self.assertTrue(self.n.rate_ok("temp_warn", "S2"))   # other drive
        self.assertTrue(self.n.rate_ok("fail", "S1"))        # fail is not limited
        self.clock[0] += 30 * 60 + 1
        self.assertTrue(self.n.rate_ok("temp_warn", "S1"))

    def test_queue_backoff_and_retry(self):
        http = HTTPRecorder()
        try:
            http.fail_next = 2
            self.cfg.d["notify"]["webhook"] = "yes"
            # secret lookup
            with open(os.path.join(self.work, "notify.secrets"), "w") as fh:
                fh.write("webhook_url = %s/hook\n" % http.url)
            os.chmod(os.path.join(self.work, "notify.secrets"), 0o600)
            n = self.n
            n.enqueue("webhook", "fail", "T", "B", "high", extra={"serial": "S1"})
            sent, rem, err = n.flush()
            self.assertEqual((sent, rem), (0, 1))
            self.assertTrue(err)
            item = n.queued()[0]
            self.assertEqual(item["tries"], 1)
            self.assertGreater(item["next_try"], self.clock[0])
            # too early
            sent, rem, _ = n.flush()
            self.assertEqual((sent, rem), (0, 1))
            # due, still failing
            self.clock[0] = item["next_try"] + 0.1
            sent, rem, _ = n.flush()
            self.assertEqual((sent, rem), (0, 1))
            # due, server now ok
            self.clock[0] = n.queued()[0]["next_try"] + 0.1
            sent, rem, err = n.flush()
            self.assertEqual((sent, rem, err), (1, 0, []))
            self.assertFalse(n.queued())
            self.assertGreaterEqual(len(http.requests), 3)
            self.assertEqual(http.requests[-1]["json"]["title"], "T")
        finally:
            http.stop()

    def test_one_backend_failing_does_not_block_another(self):
        good, bad = HTTPRecorder(), HTTPRecorder()
        bad.fail_next = 99
        try:
            with open(os.path.join(self.work, "notify.secrets"), "w") as fh:
                fh.write("webhook_url = %s/w\ndiscord_webhook = %s/d\n" % (good.url, bad.url))
            os.chmod(os.path.join(self.work, "notify.secrets"), 0o600)
            self.cfg.d["notify"]["webhook"] = "yes"
            self.cfg.d["notify"]["discord"] = "yes"
            n = burnin.Notifier(self.cfg, self.work, now=lambda: self.clock[0])
            n.emit("fail", info={"serial": "S1", "reasons": ["x"]}, flush=True)
            paths = [os.path.basename(i["_path"]) for i in n.queued()]
            self.assertTrue(any("discord" in p for p in paths))
            self.assertFalse(any("webhook" in p for p in paths))
            self.assertEqual(len(good.requests), 1)
        finally:
            good.stop()
            bad.stop()

    def test_emit_noop_when_disabled(self):
        self.cfg.d["notify"]["enabled"] = "no"
        n = burnin.Notifier(self.cfg, self.work)
        self.assertEqual(n.emit("fail", info={"serial": "S"}), 0)
        self.assertFalse(n.queued())


class Backends(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="nbe-")
        self.http = HTTPRecorder()
        self.smtp = SMTPRecorder()

    def tearDown(self):
        import shutil
        self.http.stop()
        self.smtp.stop()
        shutil.rmtree(self.work, ignore_errors=True)

    def _cfg(self, **kw):
        defaults = dict(
            ntfy="yes", ntfy_url=self.http.url + "/ntfy", ntfy_token="ntfy-secret-token",
            pushover="yes", pushover_token="po-token", pushover_user="po-user",
            pushover_url=self.http.url + "/po",
            telegram="yes", telegram_bot_token="123456789:AAHsecretTOKEN",
            telegram_chat_id="42", telegram_api=self.http.url,
            discord="yes", discord_webhook=self.http.url + "/discord",
            slack="yes", slack_webhook=self.http.url + "/slack",
            ha="yes", ha_webhook=self.http.url + "/api/webhook/ha-secret",
            ha_url=self.http.url, ha_token="ha-long-lived-token",
            ha_service="notify.mobile_app_phone",
            kuma="yes", kuma_push_url=self.http.url + "/api/push/kuma-secret",
            webhook="yes", webhook_url=self.http.url + "/generic",
            webhook_header="X-Hook: abc",
            email="yes", email_from="burn@example.com", email_to="you@example.com",
            email_smtp_host="127.0.0.1", email_smtp_port=str(self.smtp.port),
            email_smtp_tls="none", smtp_password="smtp-secret",
        )
        defaults.update(kw)
        return cfg_with(self.work, **defaults)

    def test_every_backend_shape_and_no_secret_in_status(self):
        cfg, _ = self._cfg()
        secrets = burnin.load_secrets(cfg)
        backends = burnin.list_backends(cfg, secrets)
        expected = {"email", "ntfy", "pushover", "telegram", "discord", "slack",
                    "ha_webhook", "ha_service", "kuma", "webhook"}
        self.assertEqual(set(backends), expected)
        title, body, pri = "Kitchen NAS: DRIVE FAILED ABC", "ABC FAILED\nrealloc +8", "high"
        for b in backends:
            extra = {"kuma_status": "down", "serial": "ABC"}
            msg = burnin.send_backend(cfg, secrets, b, "fail", title, body, pri, extra=extra)
            self.assertNotIn("secret", msg.lower())
            self.assertNotIn("smtp-secret", msg)
            self.assertNotIn("ntfy-secret", msg)
            self.assertNotIn("ha-long-lived", msg)
            self.assertNotIn("AAHsecret", msg)
            self.assertNotIn("kuma-secret", msg)
        # inspect recorded HTTP requests
        paths = [r["path"] for r in self.http.requests]
        self.assertTrue(any(p.startswith("/ntfy") or p == "/ntfy" for p in paths))
        self.assertTrue(any("/po" in p for p in paths))
        self.assertTrue(any("sendMessage" in p for p in paths))
        self.assertTrue(any("AAHsecret" in p for p in paths))  # telegram token is in the path of the REQUEST
        self.assertTrue(any(p.startswith("/discord") for p in paths))
        self.assertTrue(any(p.startswith("/slack") for p in paths))
        self.assertTrue(any("/api/webhook/" in p for p in paths))
        self.assertTrue(any("/api/services/notify/mobile_app_phone" in p for p in paths))
        self.assertTrue(any(p.startswith("/api/push/") and "status=down" in p for p in paths))
        self.assertTrue(any(p.startswith("/generic") for p in paths))
        # ntfy auth header present, title header present
        ntfy = next(r for r in self.http.requests if r["path"].startswith("/ntfy") or r["path"] == "/ntfy")
        self.assertEqual(ntfy["headers"].get("Title") or ntfy["headers"].get("title"), title)
        self.assertTrue((ntfy["headers"].get("Authorization") or ntfy["headers"].get("authorization") or "").startswith("Bearer "))
        # pushover form
        po = next(r for r in self.http.requests if "/po" in r["path"])
        self.assertIn("token=po-token", po["text"])
        self.assertIn("priority=1", po["text"])
        # telegram json
        tg = next(r for r in self.http.requests if "sendMessage" in r["path"])
        self.assertEqual(str(tg["json"]["chat_id"]), "42")
        self.assertIn("FAILED", tg["json"]["text"])
        # discord / slack
        dc = next(r for r in self.http.requests if r["path"].startswith("/discord"))
        self.assertIn("FAILED", dc["json"]["content"])
        sl = next(r for r in self.http.requests if r["path"].startswith("/slack"))
        self.assertIn("FAILED", sl["json"]["text"])
        # HA webhook payload + service bearer
        hw = next(r for r in self.http.requests if "/api/webhook/" in r["path"])
        self.assertEqual(hw["json"]["event"], "fail")
        self.assertEqual(hw["json"]["hostname"], "kitchen")
        hs = next(r for r in self.http.requests if "/api/services/" in r["path"])
        self.assertTrue((hs["headers"].get("Authorization") or "").startswith("Bearer ha-long-lived-token"))
        self.assertEqual(hs["json"]["title"], title)
        # generic webhook + custom header
        gw = next(r for r in self.http.requests if r["path"].startswith("/generic"))
        self.assertEqual(gw["json"]["event"], "fail")
        self.assertEqual(gw["headers"].get("X-Hook") or gw["headers"].get("x-hook"), "abc")
        # email arrived
        self.assertEqual(len(self.smtp.messages), 1)
        em = self.smtp.messages[0]
        self.assertIn("DRIVE FAILED", em["subject"])
        self.assertIn("FAILED", em["body"])
        self.assertIn("you@example.com", " ".join(em["to"]))

    def test_kuma_up_and_email_attachment(self):
        report = os.path.join(self.work, "report.txt")
        with open(report, "w") as fh:
            fh.write("PASS drive A\nFAIL drive B\n")
        cfg, _ = self._cfg(ntfy="no", pushover="no", telegram="no", discord="no", slack="no",
                           ha="no", webhook="no", kuma="yes", email="yes")
        secrets = burnin.load_secrets(cfg)
        burnin.send_backend(cfg, secrets, "kuma", "digest", "t", "all good", "normal",
                            extra={"kuma_status": "up"})
        k = next(r for r in self.http.requests if "/api/push/" in r["path"])
        self.assertIn("status=up", k["path"])
        burnin.send_backend(cfg, secrets, "email", "finish", "done", "all done", "normal",
                            attach=report)
        self.assertEqual(len(self.smtp.messages), 1)
        self.assertIn("report.txt", self.smtp.messages[0]["filename"])

    def test_world_readable_secrets_warns(self,):
        cfg, _ = self._cfg(ntfy="no", pushover="no", telegram="no", discord="no", slack="no",
                           ha="no", kuma="no", webhook="no", email="no")
        sp = os.path.join(self.work, "notify.secrets")
        with open(sp, "w") as fh:
            fh.write("ntfy_token = x\n")
        os.chmod(sp, 0o644)
        import io
        from contextlib import redirect_stderr
        buf = io.StringIO()
        with redirect_stderr(buf):
            burnin.load_secrets(cfg)
        self.assertIn("chmod 600", buf.getvalue())

    def test_env_overrides_file(self):
        cfg, _ = self._cfg(ntfy="yes", ntfy_url=self.http.url, ntfy_token="from-file")
        os.environ["BURNIN_NTFY_TOKEN"] = "from-env"
        try:
            sec = burnin.load_secrets(cfg)
            self.assertEqual(sec["ntfy_token"], "from-env")
        finally:
            del os.environ["BURNIN_NTFY_TOKEN"]

    def test_notify_test_command_reports_per_backend(self):
        cfg, path = self._cfg(ntfy="yes", email="yes", pushover="no", telegram="no",
                              discord="no", slack="no", ha="no", kuma="yes", webhook="no")
        # disable the default on, we'll pass --config
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        ns = type("A", (), {"event": "fail"})()
        with redirect_stdout(buf):
            rc = burnin.cmd_notify_test(ns, cfg)
        out = buf.getvalue()
        self.assertEqual(rc, 0)
        self.assertIn("ntfy", out)
        self.assertIn("email", out)
        self.assertIn("kuma", out)
        self.assertIn("OK", out)
        self.assertNotIn("ntfy-secret", out)
        self.assertNotIn("kuma-secret", out)
        self.assertIn("DRIVE FAILED", out)
        # kuma down because event=fail
        self.assertTrue(any("status=down" in r["path"] for r in self.http.requests if "/api/push/" in r["path"]))


class SupervisorTick(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="nsup-")
        self.http = HTTPRecorder()
        self.run_dir = os.path.join(self.work, "run")
        os.makedirs(self.run_dir)
        self.cfg, self.conf = cfg_with(
            self.work, webhook="yes", webhook_url=self.http.url + "/w",
            kuma="yes", kuma_push_url=self.http.url + "/api/push/kuma-secret",
            kuma_heartbeat_minutes="0.0001", stall_minutes="0.05",  # 3 seconds
            digest="every", digest_every_h="0.0002", poll_s="1",
            on_pattern="no", on_phase="no",
        )
        # Minimal run.json + two drive states
        run = {"version": "1.1", "created": time.time(), "mode": "quick", "patterns": ["0x00"],
               "phases": ["baseline"], "simulate": True, "conf_path": self.conf,
               "config": burnin.public_config(self.cfg), "host": "kitchen",
               "drives": [{"serial": "SIMDISK1", "model": "X", "size_bytes": 1, "dev": "/d1", "by_id": ""},
                          {"serial": "SIMDISK2", "model": "X", "size_bytes": 1, "dev": "/d2", "by_id": ""}]}
        burnin.atomic_write_json(os.path.join(self.run_dir, "run.json"), run)
        # A dummy process whose cmdline contains "burnin", so pid_alive() is true.
        self.dummy = subprocess.Popen(
            [sys.executable, "-c", "import time,sys; sys.argv[0]='burnin-dummy'; time.sleep(100000)"])
        now = time.time()
        for i, serial in enumerate(("SIMDISK1", "SIMDISK2")):
            d = os.path.join(self.run_dir, serial)
            os.makedirs(d)
            st = {"serial": serial, "model": "X", "size_bytes": 100, "status": "running",
                  "phase": "badblocks", "phase_frac": 0.4, "overall_frac": 0.4, "temp": 38,
                  "t_started": now, "t_updated": now, "pid": self.dummy.pid,
                  "fail_reasons": [], "verdict": None, "bb": {"read": 0, "write": 0, "corrupt": 0},
                  "plan": ["badblocks"], "phases": {"badblocks": {"status": "running"}},
                  "eta_total_at": now + 3600}
            burnin.atomic_write_json(os.path.join(d, "state.json"), st)

    def tearDown(self):
        import shutil
        if getattr(self, "dummy", None) and self.dummy.poll() is None:
            self.dummy.kill()
            self.dummy.wait()
        self.http.stop()
        shutil.rmtree(self.work, ignore_errors=True)

    def _proc(self):
        return burnin.NotifierProc(self.run_dir)

    def _events(self):
        ev = []
        for r in self.http.requests:
            if r["path"].startswith("/w") and r.get("json"):
                ev.append(r["json"]["event"])
        return ev

    def test_heartbeat_then_stall_then_finish(self):
        p = self._proc()
        p.tick()
        # kuma up heartbeat
        self.assertTrue(any("/api/push/" in r["path"] and "status=up" in r["path"] for r in self.http.requests))
        # stall: rewind t_updated and clear pid
        for serial in ("SIMDISK1", "SIMDISK2"):
            path = os.path.join(self.run_dir, serial, "state.json")
            st = burnin.read_json(path)
            st["pid"] = 0
            st["t_updated"] = time.time() - 200
            burnin.atomic_write_json(path, st)
        p.tick()
        self.assertIn("stall", self._events())
        # recover one? finish both as FAIL / PASS
        for serial, verdict in (("SIMDISK1", "PASS"), ("SIMDISK2", "FAIL")):
            path = os.path.join(self.run_dir, serial, "state.json")
            st = burnin.read_json(path)
            st["status"] = "passed" if verdict == "PASS" else "failed"
            st["verdict"] = verdict
            st["fail_reasons"] = ["realloc +1"] if verdict == "FAIL" else []
            st["t_updated"] = time.time()
            st["phases"] = {"badblocks": {"status": "done", "t_start": 1, "t_end": 2},
                            "verdict": {"status": "done", "t_start": 1, "t_end": 2}}
            burnin.atomic_write_json(path, st)
        p.tick()
        self.assertIn("finish", self._events())
        self.assertTrue(p.st.get("finish_sent"))
        # finish with a failure -> kuma down
        self.assertTrue(any("/api/push/" in r["path"] and "status=down" in r["path"]
                            for r in self.http.requests))
        self.assertTrue(os.path.isfile(os.path.join(self.run_dir, "report.txt")))
        # second tick must not send finish again
        n_finish = self._events().count("finish")
        p.tick()
        self.assertEqual(self._events().count("finish"), n_finish)

    def test_public_config_strips_secrets(self):
        self.cfg.d["notify"]["kuma_push_url"] = "http://example/api/push/REALSECRET"
        pub = burnin.public_config(self.cfg)
        self.assertEqual(pub["notify"].get("kuma_push_url"), "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
