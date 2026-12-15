"""Offline tests: a fake CLI and a fake indexer, no wallet, no network. Run: python3 -m unittest discover tests"""
import http.server, json, os, sqlite3, subprocess, sys, tempfile, threading, unittest

HERE = os.path.dirname(os.path.abspath(__file__)); TOOL = os.path.join(HERE, "..", "floponce.py")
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
if mode == "ok": print(json.dumps({"reply": "A summary. " * 200, "channel": "0xabc", "settle_tx": "0xdef"}))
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

if __name__ == "__main__":
    unittest.main()
