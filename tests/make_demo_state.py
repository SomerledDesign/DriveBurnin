#!/usr/bin/env python3
"""
make_demo_state.py - writes a SYNTHETIC run directory that looks like a mid-test run
(4 x 16 TB, full mode) so the dashboard can be previewed/screenshotted without waiting days.
A dummy process named 'burnin-demo' keeps the 'worker alive' check happy.

    make_demo_state.py OUTDIR [--scenario mid|fail|done]
Then:  burnin.py --config <conf> --log-dir OUTDIR attach
"""
import argparse
import json
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import burnin  # noqa: E402

SIZE = 16000900661248
MODEL = "WUH721816ALE6L4"
SERIALS = ["2PJ7X9KD", "2PJ81B3T", "2PJ7Y0MR", "2PJ80QZ4"]


def attrs(realloc=0, pending=0, crc=0, poh=0, temp=38):
    rows = {5: ("Reallocated_Sector_Ct", realloc), 9: ("Power_On_Hours", poh), 194: ("Temperature_Celsius", temp),
            196: ("Reallocated_Event_Count", realloc), 197: ("Current_Pending_Sector", pending),
            198: ("Offline_Uncorrectable", 0), 199: ("UDMA_CRC_Error_Count", crc)}
    return {str(k): {"name": n, "value": 100, "worst": 100, "thresh": 0, "raw": v} for k, (n, v) in rows.items()}


def make(outdir, scenario):
    now = time.time()
    run_dir = os.path.join(outdir, "run-demo")
    os.makedirs(run_dir, exist_ok=True)
    pats = ["0xaa", "0x55", "0xff", "0x00"]
    plan = ["baseline", "short", "long", "badblocks", "final_long"]
    drives = [{"serial": s, "model": MODEL, "size_bytes": SIZE, "dev": "/dev/sd%s" % "abcd"[i],
               "by_id": "/dev/disk/by-id/ata-%s_%s" % (MODEL, s), "firmware": "PCGNW680", "sectors": "512e"}
              for i, s in enumerate(SERIALS)]
    run = {"version": burnin.VERSION, "created": now - 3 * 86400, "mode": "full", "patterns": pats, "phases": plan,
           "simulate": False, "host": "example-host", "config": burnin.DEFAULTS, "drives": drives}
    burnin.atomic_write_json(os.path.join(run_dir, "run.json"), run)
    dummy = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(100000)", "burnin-demo"])
    sweep = SIZE / 235e6
    # (phase, phase_frac, pattern idx, io, temp, deltas, status)
    cases = [
        dict(phase="badblocks", frac=(1 * 2 + 1 + 0.47) / 8.0, pat=1, io="read", temp=41, mbps=221, overall=0.62),
        dict(phase="badblocks", frac=(2 * 2 + 0 + 0.12) / 8.0, pat=2, io="write", temp=52, mbps=248, overall=0.71, warn=["temp 52C >= 50C"]),
        dict(phase="badblocks", frac=(1 * 2 + 0 + 0.88) / 8.0, pat=1, io="write", temp=40, mbps=229, overall=0.58, pending=0, realloc=0),
        dict(phase="badblocks", frac=(1 * 2 + 1 + 0.30) / 8.0, pat=1, io="read", temp=43, mbps=233, overall=0.60, crc=0),
    ]
    if scenario == "fail":
        cases[2].update(realloc=8, pending=2)
    for i, rec in enumerate(drives):
        c = cases[i]
        d = os.path.join(run_dir, rec["serial"])
        os.makedirs(d, exist_ok=True)
        t_start = now - 3 * 86400 + i * 90
        poh = 120 + 72
        base = {"attrs": attrs(poh=120), "health": "PASSED", "temp": 33, "ata_errors": 0, "taken": t_start}
        cur = {"attrs": attrs(realloc=c.get("realloc", 0), pending=c.get("pending", 0), crc=c.get("crc", 0), poh=poh, temp=c["temp"]),
               "health": "PASSED", "temp": c["temp"], "ata_errors": 0, "taken": now}
        phases = {"baseline": {"status": "done", "t_start": t_start, "t_end": t_start + 5},
                  "short": {"status": "done", "t_start": t_start + 5, "t_end": t_start + 130},
                  "long": {"status": "done", "t_start": t_start + 130, "t_end": t_start + 130 + sweep},
                  "badblocks": {"status": "running", "t_start": t_start + 130 + sweep},
                  "final_long": {"status": "pending"}, "verdict": {"status": "pending"}}
        frac_total = (2 * len(pats))
        rem_sweeps = (1 - c["frac"]) * frac_total + 1
        st = {"serial": rec["serial"], "model": MODEL, "size_bytes": SIZE, "dev": rec["dev"], "by_id": rec["by_id"],
              "mode": "full", "status": "running", "phase": "badblocks", "phases": phases, "plan": plan,
              "patterns": pats, "patterns_done": list(range(c["pat"])), "pat_idx": c["pat"], "pat_total": 4,
              "pattern": pats[c["pat"]], "io": c["io"], "phase_frac": c["frac"], "overall_frac": c["overall"],
              "mbps": c["mbps"], "t_started": t_start, "t_updated": now, "temp": c["temp"], "temp_max": c["temp"] + 2,
              "warnings": c.get("warn", []), "baseline": base, "current": cur,
              "delta": burnin.compute_delta(base, cur), "bb": {"read": 0, "write": 0, "corrupt": 0},
              "bb_done": {"read": 0, "write": 0, "corrupt": 0}, "pass_secs": [sweep] * 3, "pid": dummy.pid, "resumes": 0,
              "fail_reasons": [], "verdict": None, "last_event": "pattern %d/4 (%s) finished: errors r/w/c = 0/0/0" % (c["pat"], pats[max(0, c["pat"] - 1)]),
              "last_event_ts": now - 600 - i * 100, "last_event_level": "info",
              "eta_phase_at": now + (1 - c["frac"]) * 8 * sweep, "eta_total_at": now + rem_sweeps * sweep + 120}
        if scenario == "fail" and i == 2:
            st["fail_reasons"] = ["Reallocated_Sector_Ct increased by 8 (allowed 0)", "Current_Pending_Sector increased by 2 (allowed 0)"]
            st["status"], st["verdict"], st["phase"] = "failed", "FAIL", "badblocks"
            st["phases"]["badblocks"].update(status="failed", t_end=now - 3600, detail="; ".join(st["fail_reasons"]))
            st["last_event"], st["last_event_level"], st["pid"] = "VERDICT: FAIL - Reallocated_Sector_Ct increased by 8 (allowed 0)", "fail", None
            st["eta_phase_at"] = st["eta_total_at"] = None
            st["frac_at_end"] = c["frac"]
        burnin.atomic_write_json(os.path.join(d, "state.json"), st)
        with open(os.path.join(d, "worker.log"), "w") as fh:
            fh.write("\n".join("%s  demo log line %d (synthetic)" % (time.strftime("%F %T"), k) for k in range(30)) + "\n")
    cur = os.path.join(outdir, "current")
    if os.path.islink(cur):
        os.unlink(cur)
    os.symlink("run-demo", cur)
    return dummy.pid


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("outdir")
    ap.add_argument("--scenario", default="mid")
    a = ap.parse_args()
    print(make(a.outdir, a.scenario))
