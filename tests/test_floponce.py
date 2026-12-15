"""Offline tests: a fake CLI and a fake indexer, no wallet, no network. Run: python3 -m unittest discover tests"""
import http.server, json, os, re, sqlite3, subprocess, sys, tempfile, threading, unittest
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__)); TOOL = os.environ.get("FLOPONCE_TOOL") or os.path.join(HERE, "..", "floponce.py")
GOLDEN = os.path.join(HERE, "golden_run.txt")    # what floponce 0.1 printed for the scenarios in test_run_output_unchanged
OFFERS = {"offers": [{"offer": {"miner": f"5Miner{i}", "minEscrow": str(10 ** 18), "maxDuration": 3600}, "model_slug": "qwen/qwen3-14b",
                      "endpoint": f"https://m{i}.example"} for i in range(5)]}

class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        b = json.dumps(OFFERS).encode(); self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers(); self.wfile.write(b)
    def log_message(self, *a): pass

FAKE = r'''#!/usr/bin/env python3
import json, os, sys
a = sys.argv; m = a[a.index("--miner") + 1]; mode = os.environ.get("FAKE_MODE", "ok")
with open(os.environ["FAKE_LOG"], "a") as f: f.write(m + "\n")
if mode == "ok": print(json.dumps({"reply": "A summary. " * 200, "channel": "0xabc", "settle_tx": "0xdef", "miner": m, "completion_tokens": 812,
                                   "finish_reason": "stop", "cooperative": True, "verified_turns": 1}))
elif mode == "short": print(json.dumps({"reply": "Too short.", "channel": "0xabc", "settle_tx": "0xdef"}))
elif mode == "sleep": import time; time.sleep(60)
elif mode == "nooffer": print("no live signed offer matches"); sys.exit(5)
elif mode == "unknown": print(json.dumps({"error": "timeout", "channel": "0x123"})); sys.exit(1)
elif mode == "fail": print(json.dumps({"error": "boom"})); sys.exit(1)
elif mode == "fee": print(json.dumps({"ok": False, "code": "SESSION_FAILED", "message": "direct session open refused: chain fee multiplier 84.5"})); sys.exit(1)
'''

class T(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = http.server.HTTPServer(("127.0.0.1", 0), H); threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.ix = f"http://127.0.0.1:{cls.srv.server_port}"
    def setUp(self):
        self.d = tempfile.mkdtemp(); self.db = os.path.join(self.d, "l.db"); self.log = os.path.join(self.d, "calls")
        self.cli = os.path.join(self.d, "fakecli"); open(self.cli, "w").close(); __import__("pathlib").Path(self.cli).write_text(FAKE); os.chmod(self.cli, 0o755)
        self.jobs = os.path.join(self.d, "jobs.jsonl")
        with open(self.jobs, "w") as f:
            for i in range(3): f.write(json.dumps({"id": f"l{i}", "prompt": "Summarise: " + "text " * 100}) + "\n")
    def run_tool(self, mode="ok", *extra):
        env = dict(os.environ, FAKE_MODE=mode, FAKE_LOG=self.log)
        return subprocess.run([sys.executable, TOOL, "--db", self.db, "run", self.jobs, "--keystore", "k.json", "--cli", self.cli,
                               "--indexer", self.ix, "--rpc", "http://127.0.0.1:9", "--gap", "0", "--wait", "0", "--max-waits", "0", *extra], env=env, capture_output=True, text=True)
    def calls(self): return __import__("pathlib").Path(self.log).read_text().split() if os.path.exists(self.log) else []
    def states(self): return sqlite3.connect(self.db).execute("SELECT line, state FROM attempts ORDER BY id").fetchall()

    def test_paid_once_across_runs(self):
        self.run_tool(); self.run_tool()
        self.assertEqual(len(self.calls()), 3)                       # second run opens nothing
        self.assertEqual({s for _, s in self.states()}, {"settled"})
    def test_unknown_is_held(self):
        self.run_tool("unknown"); self.run_tool("ok")
        self.assertEqual(len(self.calls()), 3)                       # held lines are never reopened
        self.assertTrue(all(s == "unknown" for _, s in self.states()))
    def test_fail_retries_on_other_miners(self):
        self.run_tool("fail", "--tries", "3")
        per = {}
        for l, s in self.states(): per.setdefault(l, 0); per[l] += 1
        self.assertEqual(per, {"l0": 3, "l1": 3, "l2": 3})
        calls = self.calls()
        self.assertEqual(len(set(calls[:3])), 3)                     # each retry of a line on a new miner
    def test_crash_after_open_holds_the_line(self):
        self.run_tool("fail", "--tries", "1", "--cap", "1")         # creates the ledger, one failed attempt on l0
        c = sqlite3.connect(self.db); c.execute("INSERT INTO attempts(line, ts, miner, state) VALUES('l1', 0, '5MinerX', 'opening')"); c.commit(); c.close()
        open(self.log, "w").close(); self.run_tool("ok", "--cap", "10")
        self.assertNotIn(("l1", "settled"), self.states())          # the interrupted line is held, never reopened
        self.assertIn(("l2", "settled"), self.states())
    def test_second_run_refused_while_locked(self):
        import fcntl
        self.run_tool("ok", "--cap", "0"); f = open(self.db + ".lock", "w"); fcntl.flock(f, fcntl.LOCK_EX)
        out = self.run_tool(); f.close(); self.assertIn("another floponce run", out.stderr); self.assertEqual(self.calls(), [])
    def test_fee_refusal_is_not_a_try(self):
        self.run_tool("fee", "--tries", "1", "--cap", "1", "--max-misses", "3")   # every open refused on fees: nothing counts
        self.assertTrue(all(s == "noffer" for _, s in self.states()))
        self.run_tool("ok", "--cap", "1"); self.assertIn(("l0", "settled"), self.states())
    def test_registry_pays_work_once_across_ledgers(self):
        reg = os.path.join(self.d, "work.db")
        with open(self.jobs, "w") as f: f.write(json.dumps({"id": "a1", "key": "gh:x#1", "prompt": "Summarise: " + "text " * 100}) + "\n")
        self.run_tool("ok", "--registry", reg)
        with open(self.jobs, "w") as f: f.write(json.dumps({"id": "renamed", "key": "gh:x#1", "prompt": "Summarise: " + "text " * 100}) + "\n")
        other = os.path.join(self.d, "other.db"); env = dict(os.environ, FAKE_MODE="ok", FAKE_LOG=self.log)
        subprocess.run([sys.executable, TOOL, "--db", other, "run", self.jobs, "--keystore", "k.json", "--cli", self.cli, "--indexer", self.ix,
                        "--rpc", "http://127.0.0.1:9", "--gap", "0", "--wait", "0", "--max-waits", "0", "--registry", reg], env=env, capture_output=True)
        self.assertEqual(len(self.calls()), 1)                       # same key, new id, new ledger: not paid again
    def test_registry_frees_key_when_nothing_paid(self):
        reg = os.path.join(self.d, "work.db")
        with open(self.jobs, "w") as f: f.write(json.dumps({"id": "a1", "key": "gh:x#2", "prompt": "Summarise: " + "text " * 100}) + "\n")
        self.run_tool("fail", "--registry", reg, "--tries", "1")
        self.assertEqual(sqlite3.connect(reg).execute("SELECT count(*) FROM work").fetchone()[0], 0)
    def test_registry_frees_key_when_the_open_is_not_recorded(self):
        reg = os.path.join(self.d, "work.db")
        with open(self.jobs, "w") as f: f.write(json.dumps({"id": "a1", "key": "gh:x#3", "prompt": "Summarise: " + "text " * 100}) + "\n")
        self.run_tool("ok", "--cap", "0")                            # creates the ledger
        c = sqlite3.connect(self.db); c.execute("CREATE TRIGGER boom BEFORE INSERT ON attempts BEGIN SELECT RAISE(ABORT, 'disk full'); END"); c.close()
        out = self.run_tool("ok", "--registry", reg)
        self.assertNotEqual(out.returncode, 0); self.assertIn("disk full", out.stderr); self.assertEqual(self.calls(), [])
        self.assertEqual(sqlite3.connect(reg).execute("SELECT count(*) FROM work").fetchone()[0], 0)   # nothing paid: key free again
    def test_cap(self):
        self.run_tool("ok", "--cap", "2"); self.assertEqual(len(self.calls()), 2)
    def test_guard_blocks_prefill_heavy(self):
        with open(self.jobs, "w") as f: f.write(json.dumps({"id": "big", "prompt": "x" * 40000, "max_tokens": 200}) + "\n")
        out = self.run_tool(); self.assertIn("skip big", out.stdout); self.assertEqual(self.calls(), [])
    def test_exclude(self):
        ex = os.path.join(self.d, "ex.txt"); open(ex, "w").write("\n".join(f"5Miner{i}" for i in range(5)))
        self.run_tool("ok", "--exclude", ex, "--min-pool", "1"); self.assertEqual(self.calls(), [])

    # ---------- ledger columns and the run_status row (what `watch` reads) ----------
    def status_row(self):
        c = sqlite3.connect(self.db); c.row_factory = sqlite3.Row; return dict(c.execute("SELECT * FROM run_status WHERE id=1").fetchone())
    def one_line(self, prompt="Summarise: " + "text " * 100):
        with open(self.jobs, "w") as f: f.write(json.dumps({"id": "l0", "prompt": prompt}) + "\n")
    def test_old_ledger_migrates(self):
        c = sqlite3.connect(self.db); c.execute("""CREATE TABLE attempts(id INTEGER PRIMARY KEY, line TEXT, ts INTEGER, miner TEXT, model TEXT,
                 escrow REAL, indexer TEXT, state TEXT, channel TEXT, settle_tx TEXT, reply TEXT, detail TEXT, prompt_chars INTEGER)""")
        c.execute("INSERT INTO attempts(line, ts, miner, state, escrow) VALUES('old', 1, '5MinerX', 'settled', 1.0)"); c.commit(); c.close()
        for _ in range(2):                                           # idempotent
            p = subprocess.run([sys.executable, TOOL, "--db", self.db, "status"], capture_output=True, text=True); self.assertEqual(p.returncode, 0)
        c = sqlite3.connect(self.db); cols = {r[1] for r in c.execute("PRAGMA table_info(attempts)")}
        self.assertTrue({"end_ts", "completion_tokens", "finish_reason", "cooperative", "verified_turns", "planned_gn", "reply_note"} <= cols)
        self.assertEqual(c.execute("SELECT line, state, end_ts FROM attempts").fetchall(), [("old", "settled", None)])
        self.assertEqual(c.execute("SELECT count(*) FROM run_status").fetchone()[0], 0)
    def test_outcome_columns_land(self):
        self.one_line(); self.run_tool("ok")
        r = sqlite3.connect(self.db).execute("SELECT ts, end_ts, completion_tokens, finish_reason, cooperative, verified_turns, planned_gn, reply_note "
                                             "FROM attempts").fetchone()
        self.assertGreaterEqual(r[1], r[0]); self.assertEqual(r[2:6], (812, "stop", 1, 1))
        self.assertEqual(r[6], 30 * (__import__("math").ceil(len("Summarise: " + "text " * 100) / 3.3) + 1200)); self.assertIsNone(r[7])
        os.remove(self.db); self.run_tool("short")
        self.assertEqual(sqlite3.connect(self.db).execute("SELECT state, reply_note FROM attempts").fetchone(), ("settled", "reply too short (10 chars)"))
    def test_run_status_after_a_run(self):
        with open(self.jobs, "a") as f: f.write(json.dumps({"id": "big", "prompt": "x" * 40000, "max_tokens": 200}) + "\n")
        p = self.run_tool("ok", "--password-env", "FAKE_PW"); s = self.status_row()
        self.assertEqual((s["phase"], s["stop_reason"], s["model"], s["cap"], s["dry_run"]), ("stopped", "end of the job file", "qwen/qwen3-14b", 20, 0))
        self.assertGreater(s["pid"], 1); self.assertLessEqual(s["started_ts"], s["updated_ts"])
        lines = json.loads(s["lines"]); self.assertEqual([x["id"] for x in lines], ["l0", "l1", "l2", "big"])
        self.assertIsNone(lines[0]["guard"]); self.assertIn("G_n planned", lines[3]["guard"])
        dump = "\n".join(sqlite3.connect(self.db).iterdump())          # never a keystore path, password variable, jobs path or argv
        for secret in ("k.json", "FAKE_PW", self.jobs, "--keystore", self.cli): self.assertNotIn(secret, dump)
    def test_dry_run_writes_status_but_no_attempt(self):
        self.run_tool("ok", "--dry-run"); self.assertEqual(self.states(), [])
        s = self.status_row(); self.assertEqual((s["phase"], s["dry_run"]), ("stopped", 1)); self.assertIn("dry run: would open", s["note"])
    def test_refused_run_leaves_status_alone(self):
        import fcntl
        self.run_tool("ok", "--cap", "0"); before = self.status_row(); f = open(self.db + ".lock", "w"); fcntl.flock(f, fcntl.LOCK_EX)
        out = self.run_tool(); f.close(); self.assertIn("another floponce run", out.stderr); self.assertEqual(self.status_row(), before)
    def start_sleeping_run(self):
        env = dict(os.environ, FAKE_MODE="sleep", FAKE_LOG=self.log)
        p = subprocess.Popen([sys.executable, TOOL, "--db", self.db, "run", self.jobs, "--keystore", "k.json", "--cli", self.cli, "--indexer", self.ix,
                              "--rpc", "http://127.0.0.1:9", "--gap", "0"], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        for _ in range(200):
            try:
                if self.states() == [("l0", "opening")] and self.status_row()["phase"] == "in_session": return p
            except (sqlite3.Error, TypeError): pass                  # not created yet
            __import__("time").sleep(0.05)
        p.kill(); self.fail("the run never reached in_session")
    def test_ctrl_c_holds_the_line_and_records_the_stop(self):
        import signal
        p = self.start_sleeping_run(); p.send_signal(signal.SIGINT); out, err = p.communicate(timeout=20)
        self.assertNotEqual(p.returncode, 0); self.assertIn("KeyboardInterrupt", err)
        s = self.status_row(); self.assertEqual(s["phase"], "stopped"); self.assertEqual(s["stop_reason"], "interrupted (Ctrl-C); l0 is HELD until resolve")
        self.assertEqual(self.states(), [("l0", "opening")])          # held, not failed: a new run won't reopen it
    def test_kill_leaves_the_status_unstopped(self):
        p = self.start_sleeping_run(); p.kill(); p.communicate(timeout=20)
        self.assertEqual(self.status_row()["phase"], "in_session"); self.assertEqual(self.states(), [("l0", "opening")])

    # ---------- `run` prints exactly what floponce 0.1 printed (unattended jobs parse it) ----------
    def seeded_run(self, d, mode, jobs, *extra, tool=TOOL):
        """One `run` with random seeded, so the miner picks match between versions."""
        code = "import random, runpy, sys; random.seed(7); sys.argv = sys.argv[1:]; runpy.run_path(sys.argv[0], run_name='__main__')"
        env = dict(os.environ, FAKE_MODE=mode, FAKE_LOG=os.path.join(d, "calls"))
        return subprocess.run([sys.executable, "-c", code, tool, "--db", os.path.join(d, "l.db"), "run", jobs, "--keystore", "k.json",
                               "--password-env", "FAKE_PW", "--cli", self.cli, "--indexer", self.ix, "--rpc", "http://127.0.0.1:9",
                               "--gap", "0", "--wait", "0", "--max-waits", "0", *extra], env=env, capture_output=True, text=True)
    def transcript(self, tool=TOOL, extra=()):
        def jobs(d, lines):
            p = os.path.join(d, "jobs.jsonl"); Path(p).write_text("".join(json.dumps(x) + "\n" for x in lines)); return p
        three = [{"id": f"l{i}", "prompt": "Summarise: " + "text " * 100} for i in range(3)]
        ex = os.path.join(self.d, "ex.txt"); Path(ex).write_text("\n".join(f"5Miner{i}" for i in range(5)))
        scenarios = [
            ("ok, then a re-run", three, [("ok",), ("ok",)]),
            ("fail, 2 tries", three, [("fail", "--tries", "2")]),
            ("unknown is held, then ok", three, [("unknown",), ("ok",)]),
            ("fee refusals", three, [("fee", "--tries", "1", "--cap", "1", "--max-misses", "3")]),
            ("no offer", three, [("nooffer", "--max-misses", "2")]),
            ("cap 2", three, [("ok", "--cap", "2")]),
            ("guard skips", [{"id": "big", "prompt": "x" * 40000, "max_tokens": 200}, {"id": "pad", "prompt": "y" * 9000, "max_tokens": 100}] + three[:1],
             [("ok",)]),
            ("dry run", three, [("ok", "--dry-run")]),
            ("min pool wait", three, [("ok", "--min-pool", "9", "--max-waits", "1")]),
            ("exclude all", three, [("ok", "--exclude", ex, "--min-pool", "1")]),
            ("short reply", three, [("short", "--cap", "1")]),
            ("indexer down", three, [("ok", "--cap", "1", "--indexer", "http://127.0.0.1:9")]),
            ("registry key claimed", [{"id": "a", "key": "k#1", "prompt": "Summarise: " + "text " * 100},
                                      {"id": "b", "key": "k#1", "prompt": "Summarise: " + "text " * 100}], [("ok", "--registry", "REG")]),
            ("lock refused", three, [("ok", "LOCKED")]),
        ]
        out = []
        for n, (name, lines, runs) in enumerate(scenarios):
            d = os.path.join(self.d, f"s{n}"); os.makedirs(d); jf = jobs(d, lines)
            for mode, *args in runs:
                held = None
                if "LOCKED" in args:
                    import fcntl; args.remove("LOCKED"); held = open(os.path.join(d, "l.db.lock"), "w"); fcntl.flock(held, fcntl.LOCK_EX)
                args = [os.path.join(d, "reg.db") if x == "REG" else x for x in args]
                p = self.seeded_run(d, mode, jf, *args, *extra, tool=tool)
                if held: held.close()
                out += [f"## {name}: {mode} {' '.join(args)}", f"rc {p.returncode}", "-- stdout", p.stdout.rstrip("\n"), "-- stderr", p.stderr.rstrip("\n")]
        t = "\n".join(out) + "\n"
        t = re.sub(r"(?m)^\d\d:\d\d:\d\d ", "HH:MM:SS ", t).replace(self.d, "<D>")
        t = re.sub(r"127\.0\.0\.1:(?!9\b)\d+", "127.0.0.1:PORT", t); return re.sub(r"\[Errno \d+\]", "[Errno N]", t)
    def test_run_output_unchanged(self):
        got = self.transcript()
        if os.environ.get("FLOPONCE_WRITE_GOLDEN"): Path(GOLDEN).write_text(got)
        self.assertEqual(got, Path(GOLDEN).read_text())

if __name__ == "__main__":
    unittest.main()
