"""Offline tests: a fake CLI and a fake indexer, no wallet, no network. Run: python3 -m unittest discover tests"""
import hashlib, http.server, importlib.util, io, json, os, re, sqlite3, subprocess, sys, tempfile, threading, time, unittest, unittest.mock
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__)); TOOL = os.environ.get("FLOPONCE_TOOL") or os.path.join(HERE, "..", "floponce.py")
GOLDEN = os.path.join(HERE, "golden_run.txt")    # what floponce 0.1 printed for the scenarios in test_run_output_unchanged
OFFERS = {"offers": [{"offer": {"miner": f"5Miner{i}", "minEscrow": str(10 ** 18), "maxDuration": 3600}, "model_slug": "qwen/qwen3-14b",
                      "endpoint": f"https://m{i}.example"} for i in range(5)]}

def load_tool():
    spec = importlib.util.spec_from_file_location("floponce", TOOL); m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); return m
try: import rich; HAVE_RICH = True
except ImportError: HAVE_RICH = False

def on_pty(cmd, keys=b"", delay=1.5, cwd=None, env=None, timeout=30, when=None):
    """Run cmd with stdin/stdout/stderr on a 100x40 pseudo-terminal; type `keys` after `delay` s, or once when() is true.
    -> (returncode, output)."""
    import fcntl, pty, select, struct, termios
    m, sl = pty.openpty(); fcntl.ioctl(sl, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 100, 0, 0))
    def ctty(): os.setsid(); fcntl.ioctl(0, termios.TIOCSCTTY, 0)      # the pty becomes the controlling terminal: Ctrl-C is SIGINT
    p = subprocess.Popen(cmd, stdin=sl, stdout=sl, stderr=sl, cwd=cwd, env=dict(env or os.environ, TERM="xterm"), close_fds=True,
                         preexec_fn=ctty); os.close(sl)
    out, t0, sent = b"", time.time(), not keys
    while time.time() - t0 < timeout:
        if not sent and (when() if when else time.time() - t0 > delay): os.write(m, keys); sent = True
        if select.select([m], [], [], 0.1)[0]:
            try: d = os.read(m, 65536)
            except OSError: d = b""
            out += d
            if d: continue
        if p.poll() is not None: break
    else:
        p.kill()
    os.close(m); return p.wait(), re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", out.decode(errors="replace"))    # without SGR/cursor codes

LEADER = """import os, signal, subprocess, sys
for x in (signal.SIGINT, signal.SIGQUIT): signal.signal(x, lambda *_: None)
p = subprocess.Popen(sys.argv[2:], close_fds=True); f = os.fdopen(int(sys.argv[1]), "w"); print(p.pid, file=f, flush=True); print(p.wait(), file=f, flush=True)
while True: signal.pause()"""
class Term:
    """A command on a 100x60 pseudo-terminal, which a test can read, type into and signal while it runs. Like a shell, its parent outlives it,
    so the settings that it leaves the terminal with can be read."""
    def __init__(self, cmd, env=None, **io_):
        import fcntl, pty, struct, termios
        self.m, self.sl = pty.openpty(); fcntl.ioctl(self.sl, termios.TIOCSWINSZ, struct.pack("HHHH", 60, 100, 0, 0)); self.before = self.settings(); r, w = os.pipe()
        def ctty(): os.setsid(); fcntl.ioctl(2, termios.TIOCSCTTY, 0)
        self.shell = subprocess.Popen([sys.executable, "-c", LEADER, str(w), *cmd], **dict(dict(stdin=self.sl, stdout=self.sl, stderr=self.sl), **io_),
                                      env=dict(env or os.environ, TERM="xterm"), preexec_fn=ctty, pass_fds=(w,)); os.close(w)
        self.info = os.fdopen(r); self.pid = int(self.info.readline()); self.raw, self.at = b"", 0
    def settings(self):
        import termios; x = termios.tcgetattr(self.sl); x[3] &= ~termios.PENDIN; return x      # PENDIN: the system's own note, not a setting
    def cbreak(self): import termios; return not self.settings()[3] & (termios.ICANON | termios.ECHO) and bool(self.settings()[3] & termios.ISIG)
    def text(self): return re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", self.raw[self.at:].decode(errors="replace"))      # since the last type()
    def read(self, t=0.05):
        import select
        while select.select([self.m], [], [], t)[0]: self.raw += os.read(self.m, 65536); t = 0
    def until(self, what, timeout=20):
        """Read until the text since the last type() matches, or a function returns true."""
        t0 = time.time()
        while not (what() if callable(what) else re.search(what, self.text())):
            self.read()
            if time.time() - t0 > timeout: self.close(); raise AssertionError(f"never saw {what!r} in ...{self.text()[-3000:]}")
        return self.text()
    def type(self, keys): self.read(); self.at = len(self.raw); os.write(self.m, keys)
    def kill(self, sig): os.kill(self.pid, sig)
    def close(self):
        import signal
        try: self.kill(signal.SIGKILL)
        except ProcessLookupError: pass
        self.shell.kill(); self.shell.wait(); [os.close(f) for f in (self.m, self.sl)]; self.info.close()
    def end(self, timeout=20):
        """-> (the command's exit code, the terminal's settings after it)"""
        import select
        self.until(lambda: select.select([self.info], [], [], 0)[0], timeout); rc = int(self.info.readline()); self.read(); after = self.settings(); self.close()
        return rc, after

class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        b = json.dumps(OFFERS).encode(); self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers(); self.wfile.write(b)
    def log_message(self, *a): pass

FAKE = r'''#!/usr/bin/env python3
import json, os, sys, time
a = sys.argv; m = a[a.index("--miner") + 1]; mode = os.environ.get("FAKE_MODE", "ok")
with open(os.environ["FAKE_LOG"], "a") as f: f.write(m + "\n")
time.sleep(float(os.environ.get("FAKE_WAIT", 0)))
if mode == "ok": print(json.dumps({"reply": "A summary. " * 200, "channel": "0xabc", "settle_tx": "0xdef", "miner": m, "completion_tokens": 812,
                                   "finish_reason": "stop", "cooperative": True, "verified_turns": 1}))
elif mode == "short": print(json.dumps({"reply": "Too short.", "channel": "0xabc", "settle_tx": "0xdef"}))
elif mode == "sleep": import time; time.sleep(60)
elif mode == "nooffer": print("no live signed offer matches"); sys.exit(5)
elif mode == "unknown": print(json.dumps({"error": "timeout", "channel": "0x123"})); sys.exit(1)
elif mode == "fail": print(json.dumps({"error": "boom"})); sys.exit(1)
elif mode == "errchannel": print(json.dumps({"ok": False, "code": "SESSION_FAILED", "message": "direct session failed; on-chain recovery failed",
                                             "channel": "0x" + "9" * 64}, indent=2), file=sys.stderr); sys.exit(1)      # how the real CLI reports it
elif mode == "errtext": print("warning: {odd\nfatal: recovery failed (channel 0x" + "8" * 64 + ")", file=sys.stderr); sys.exit(1)
elif mode == "errnooffer": print(json.dumps({"ok": False, "message": "no live signed offer matches the miner"}, indent=2), file=sys.stderr); sys.exit(1)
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
    def test_examples_run_as_documented(self):
        root = os.path.dirname(TOOL); text = __import__("pathlib").Path(root, "examples", "README.md").read_text()
        cmds = [l.split() for l in text.splitlines() if l.startswith("python3 floponce.py") and " run " in l]
        self.assertEqual(len(cmds), 4); ids = []
        with open(os.path.join(self.d, "mine.txt"), "w") as f: f.write("# none\n")
        for c in cmds:
            self.assertEqual(c[-1], "--dry-run"); jobs = c[c.index("run") + 1]; cap = int(c[c.index("--cap") + 1])
            with open(os.path.join(root, jobs)) as f: lines = [json.loads(l) for l in f]
            ids += [j["id"] for j in lines]; self.assertEqual(cap, len(lines) + 1)
            self.assertIn(f"| {cap * int(c[c.index('--max-flop') + 1])} FLOP |", text)
            args = [os.path.join(root, x) if x == jobs else os.path.join(self.d, "mine.txt") if x.endswith("my-miners.txt") else x for x in c[2:-1]]
            fake = ["--cli", self.cli, "--indexer", self.ix, "--rpc", "http://127.0.0.1:9", "--gap", "0", "--wait", "0", "--max-waits", "0", "--max-flop", "9"]
            env = dict(os.environ, FAKE_MODE="ok", FAKE_LOG=self.log); before = len(self.calls())
            for extra, opened in ((["--dry-run"], 0), ([], len(lines)), ([], 0)):      # a dry run, a real one, and the same again
                p = subprocess.run([sys.executable, TOOL, *args, *fake, *extra], cwd=self.d, env=env, capture_output=True, text=True)
                self.assertEqual(p.returncode, 0, p.stderr); self.assertEqual(len(self.calls()) - before, opened, (jobs, extra, p.stdout)); before = len(self.calls())
        self.assertEqual(len(ids), len(set(ids)))
    def test_bug_report(self):
        script = os.path.join(os.path.dirname(TOOL), "examples", "bug_report.py"); self.run_tool("errchannel"); self.run_tool("ok")
        before = open(self.db, "rb").read()
        p = subprocess.run([sys.executable, script, self.db], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr); self.assertIn("held: outcome unknown", p.stdout); self.assertIn("0x" + "9" * 64, p.stdout)
        for private in ("Summarise:", "A summary.", self.d): self.assertNotIn(private, p.stdout)
        self.assertEqual(open(self.db, "rb").read(), before); self.assertNotEqual(subprocess.run([sys.executable, script, self.db + "x"], capture_output=True).returncode, 0)
    def test_unknown_is_held(self):
        self.run_tool("unknown"); self.run_tool("ok")
        self.assertEqual(len(self.calls()), 3)                       # held lines are never reopened
        self.assertTrue(all(s == "unknown" for _, s in self.states()))
    def test_a_channel_named_on_stderr_is_held_not_retried(self):
        for mode, digit in (("errchannel", "9"), ("errtext", "8")):
            [os.remove(f) for f in (self.db, self.db + "-wal", self.db + "-shm", self.log) if os.path.exists(f)]; self.one_line()
            self.run_tool(mode, "--tries", "3"); self.run_tool("ok"); self.assertEqual(len(self.calls()), 1, mode)      # never opened again
            self.assertEqual(sqlite3.connect(self.db).execute("SELECT state, channel FROM attempts").fetchall(), [("unknown", "0x" + digit * 64)])
        [os.remove(f) for f in (self.db, self.db + "-wal", self.db + "-shm") if os.path.exists(f)]; self.run_tool("errnooffer", "--max-misses", "1")
        self.assertEqual(sqlite3.connect(self.db).execute("SELECT state, detail FROM attempts").fetchone(), ("noffer", "no live signed offer matches the miner"))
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
    def test_refused_run_does_not_migrate(self):
        import fcntl
        c = sqlite3.connect(self.db); c.execute("CREATE TABLE attempts(id INTEGER PRIMARY KEY, line TEXT, ts INTEGER, miner TEXT, state TEXT)"); c.close()
        f = open(self.db + ".lock", "w"); fcntl.flock(f, fcntl.LOCK_EX); out = self.run_tool(); f.close()
        self.assertIn("another floponce run", out.stderr)
        self.assertEqual([r[0] for r in sqlite3.connect(self.db).execute("SELECT name FROM sqlite_master WHERE type='table'")], ["attempts"])
    def test_refused_run_leaves_status_alone(self):
        import fcntl
        self.run_tool("ok", "--cap", "0"); before = self.status_row(); f = open(self.db + ".lock", "w"); fcntl.flock(f, fcntl.LOCK_EX)
        out = self.run_tool(); f.close(); self.assertIn("another floponce run", out.stderr); self.assertEqual(self.status_row(), before)
    def start_sleeping_run(self, *extra):
        env = dict(os.environ, FAKE_MODE="sleep", FAKE_LOG=self.log)
        p = subprocess.Popen([sys.executable, TOOL, "--db", self.db, "run", self.jobs, "--keystore", "k.json", "--cli", self.cli, "--indexer", self.ix,
                              "--rpc", "http://127.0.0.1:9", "--gap", "0", *extra], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        for _ in range(200):
            try:
                if self.states() == [("l0", "opening")] and self.status_row()["phase"] == "in_session": return p
            except (sqlite3.Error, TypeError): pass                  # not created yet
            __import__("time").sleep(0.05)
        p.kill(); self.fail("the run never reached in_session")
    def test_ctrl_c_holds_the_line_and_records_the_stop(self):
        import signal
        p = self.start_sleeping_run(); p.send_signal(signal.SIGINT); out, err = p.communicate(timeout=20)
        self.assertEqual(p.returncode, 130); self.assertNotIn("Traceback", err)
        self.assertIn("floponce: interrupted (Ctrl-C); l0 is HELD until the chain shows how it ended", err)
        s = self.status_row(); self.assertEqual(s["phase"], "stopped"); self.assertEqual(s["stop_reason"], "interrupted (Ctrl-C); l0 is HELD until the chain shows how it ended")
        self.assertEqual(self.states(), [("l0", "opening")])          # held, not failed: a new run won't reopen it
    def test_kill_leaves_the_status_unstopped(self):
        p = self.start_sleeping_run(); p.kill(); p.communicate(timeout=20)
        self.assertEqual(self.status_row()["phase"], "in_session"); self.assertEqual(self.states(), [("l0", "opening")])

    # ---------- watch, run --live, bare command ----------
    def tool(self, *args, cwd=None):
        return subprocess.run([sys.executable, TOOL, *args], capture_output=True, text=True, cwd=cwd)
    def mixed_ledger(self):
        """3 settled, 1 held (interrupted), 1 skipped by a guard."""
        with open(self.jobs, "a") as f: f.write(json.dumps({"id": "big", "prompt": "x" * 40000, "max_tokens": 200}) + "\n")
        self.run_tool("ok", "--password-env", "FAKE_PW")
        c = sqlite3.connect(self.db); c.execute("INSERT INTO attempts(line, ts, miner, model, escrow, state) VALUES('l9', 1, '5MinerHeldFixture', 'qwen/qwen3-14b', 1.0, 'opening')")
        c.commit(); c.close()
    def ledger_bytes(self): return hashlib.sha256(Path(self.db).read_bytes()).hexdigest()
    def test_watch_without_a_terminal_prints_one_snapshot(self):
        self.mixed_ledger(); before = self.ledger_bytes()
        p = self.tool("watch", "--db", self.db); out = p.stdout
        self.assertEqual(p.returncode, 0); self.assertEqual(out.count("READ-ONLY: SPENDS NOTHING"), 1)
        for label in ("DONE: end of the job file", "3.0 FLOP", "SETTLED MAX adds the offer minimums of all runs. It is not the bill.", "4/20 opened in all", "CAP counts all runs, failed and held lines too. A refusal does not.",
                      "RECENT MINERS  one session at a time, not parallel lanes", "LOG  from the ledger", "reply accepted", "3 settled, 1 held",
                      "HELD: l9: a new run asks the chain how these lines ended", "skipped", "5MinerHe"):
            self.assertIn(label, out)
        for secret in ("k.json", "FAKE_PW", self.d, "5MinerHeldFixture", "\x1b["): self.assertNotIn(secret, out)
        self.assertEqual(self.ledger_bytes(), before); self.assertFalse(os.path.exists(self.db + ".lock") and os.path.getsize(self.db + ".lock"))
    def test_watch_opens_nothing_it_should_not(self):
        p = self.tool("watch", "--db", os.path.join(self.d, "none.db"))
        self.assertNotEqual(p.returncode, 0); self.assertIn("no ledger at", p.stderr); self.assertEqual(sorted(os.listdir(self.d)), ["fakecli", "jobs.jsonl"])
        self.one_line(); self.run_tool("ok"); os.remove(self.db + ".lock")
        self.tool("watch", "--db", self.db); self.tool("--db", self.db, "watch", "--once")
        self.assertFalse(os.path.exists(self.db + ".lock"))           # never touches the run lock
    def test_watch_reads_an_old_ledger_without_migrating_it(self):
        c = sqlite3.connect(self.db); c.execute("""CREATE TABLE attempts(id INTEGER PRIMARY KEY, line TEXT, ts INTEGER, miner TEXT, model TEXT,
                 escrow REAL, indexer TEXT, state TEXT, channel TEXT, settle_tx TEXT, reply TEXT, detail TEXT, prompt_chars INTEGER)""")
        c.execute("INSERT INTO attempts(line, ts, miner, model, state, escrow) VALUES('old', 1, '5MinerOld0', 'qwen/qwen3-14b', 'settled', 1.0)"); c.commit(); c.close()
        before = self.ledger_bytes(); p = self.tool("watch", "--db", self.db)
        self.assertEqual(p.returncode, 0); self.assertIn("no run status in this ledger", p.stdout); self.assertIn("no reply verdict recorded", p.stdout)
        self.assertEqual(self.ledger_bytes(), before)
        cols = {r[1] for r in sqlite3.connect(self.db).execute("PRAGMA table_info(attempts)")}; self.assertNotIn("end_ts", cols)
    def test_stale_run_is_the_loudest_line(self):
        p = self.start_sleeping_run(); p.kill(); p.communicate(timeout=20)
        out = self.tool("watch", "--db", self.db).stdout
        self.assertIn("STALE: the run (pid", out); self.assertIn("HELD: l0: a new run asks the chain how these lines ended", out)
    def test_watch_shows_a_live_session(self):
        p = self.start_sleeping_run()
        try: out = self.tool("watch", "--db", self.db).stdout
        finally: p.kill(); p.communicate(timeout=20)
        self.assertIn("LIVE  pid ok", out); self.assertIn("l0 in session on 5Miner", out); self.assertIn("No progress shows until the CLI exits.", out)
        self.assertIn("not settled yet", out); self.assertRegex(out, r"in session\s+1/3\s+5Miner\d")
        self.assertRegex(out, r"\+ OPENED \d\d:\d\d:\d\d .* / 70:00   EXPLORER -        TIME USED: #( \.)+ ")
    def test_bare_command(self):
        p = self.tool(cwd=self.d)                                     # no terminal: usage, exit 2, nothing created
        self.assertEqual(p.returncode, 2); self.assertIn("usage:", p.stderr); self.assertNotIn("floponce.db", os.listdir(self.d))
        rc, out = on_pty([sys.executable, TOOL], cwd=self.d)          # a terminal but no ledger: the same
        self.assertEqual(rc, 2); self.assertIn("usage:", out); self.assertNotIn("floponce.db", os.listdir(self.d))
        self.one_line(); self.run_tool("ok"); os.rename(self.db, os.path.join(self.d, "floponce.db"))
        rc, out = on_pty([sys.executable, TOOL], b"q", cwd=self.d)    # a terminal and a ledger: the read-only view, q quits
        self.assertEqual(rc, 0); self.assertIn("READ-ONLY: SPENDS NOTHING", out); self.assertRegex(out, r" q\s+quit")
        rc, out = on_pty([sys.executable, TOOL, "--db", os.path.join(self.d, "floponce.db")], b"\x03")   # Ctrl-C quits too
        self.assertEqual(rc, 0); self.assertIn("READ-ONLY", out)
    def test_run_live_without_a_terminal_changes_nothing(self):
        note = "floponce: --live needs a terminal; running without the live view\n"       # one line on stderr; stdout as before
        self.assertEqual(self.transcript(extra=("--live",), drop=note), Path(GOLDEN).read_text())
        self.assertEqual(self.run_tool("ok", "--live").stderr, note)
    @unittest.skipUnless(HAVE_RICH, "rich is not installed (optional)")
    def test_the_tall_name_needs_colour_and_unicode(self):
        self.one_line(); self.run_tool("ok"); env = {k: x for k, x in os.environ.items() if k != "NO_COLOR"}
        for more, args, tall in (({}, (), True), ({"NO_COLOR": "1"}, (), False), ({}, ("--plain",), False)):
            rc, out = on_pty([sys.executable, TOOL, "--db", self.db, "watch", *args], b"q", env=dict(env, PYTHONIOENCODING="utf-8", **more)); self.assertEqual(rc, 0, out)
            self.assertEqual(("█▄▄ █▄█ █▀▀ █▄█ █ ▀█" in out, bool(re.search(r"floponce +READ-ONLY", out))), (tall, not tall), (more, args))
    def live_run(self, mode, *extra, keys=b"", when=None):
        return on_pty([sys.executable, TOOL, "--db", self.db, "run", self.jobs, "--keystore", "k.json", "--cli", self.cli, "--indexer", self.ix,
                       "--rpc", "http://127.0.0.1:9", "--gap", "0", "--live", *extra], keys, env=dict(os.environ, FAKE_MODE=mode, FAKE_LOG=self.log), when=when)
    def in_session(self):
        try: return self.status_row()["phase"] == "in_session"
        except (sqlite3.Error, TypeError): return False
    def test_run_live_in_a_terminal(self):
        for extra in (("--plain",), ()):                             # the stdlib view, then Rich if it is installed
            self.one_line(); [os.remove(f) for f in (self.db, self.db + "-wal", self.db + "-shm") if os.path.exists(f)]
            rc, out = self.live_run("ok", *extra)
            self.assertEqual(rc, 0); self.assertNotIn("l0: settled settled", out); self.assertNotIn("l0 -> ", out)       # the view says both
            self.assertRegex(out, r"l0\s+\S\s+settled"); self.assertIn("PAID RUN", out); self.assertNotIn("SPENDS NOTHING", out)
            self.assertIn("DONE: end of the job file", out); self.assertRegex(out, r"ctrl-c\s+stop the run")
            self.assertNotIn("k.json", out.split("l0 ->")[-1]); self.assertEqual(self.states(), [("l0", "settled")])
    def test_run_live_ctrl_c_holds_the_line(self):
        for extra in (("--plain",), ()):                             # the stdlib view, then Rich if it is installed
            self.one_line(); [os.remove(f) for f in (self.db, self.db + "-wal", self.db + "-shm") if os.path.exists(f)]
            rc, out = self.live_run("sleep", *extra, keys=b"\x03", when=self.in_session)
            self.assertEqual(rc, 130); self.assertNotIn("Traceback", out); self.assertIn("DONE: interrupted (Ctrl-C); l0 is HELD until the chain shows how it ended", out)
            self.assertEqual(self.states(), [("l0", "opening")]); self.assertEqual(self.status_row()["phase"], "stopped")

    # ---------- --wallet-lock: one wallet shared with other tools ----------
    def waiting(self):
        try: return self.status_row()["phase"] == "waiting_wallet"
        except (sqlite3.Error, TypeError): return False
    def test_wallet_lock_waits_in_the_live_view_then_runs_and_frees_it(self):
        lock = os.path.join(self.d, "w.lock")
        for extra in (("--plain",), ()):                             # the stdlib view, then Rich if it is installed
            self.one_line(); [os.remove(f) for f in (self.db, self.db + "-wal", self.db + "-shm", self.log) if os.path.exists(f)]
            os.mkdir(lock); seen = []
            def free():
                for _ in range(200):
                    if self.waiting(): break
                    time.sleep(0.05)
                time.sleep(1.5); seen.append(self.calls()); os.rmdir(lock)      # the view redraws once a second
            t = threading.Thread(target=free); t.start(); rc, out = self.live_run("ok", "--wallet-lock", lock, *extra); t.join()
            self.assertEqual((rc, seen), (0, [[]])); self.assertEqual(self.states(), [("l0", "settled")])      # nothing opened while it waited
            self.assertRegex(out, r"WAITING: another program is using this wallet; starts when it finishes \((◷ )?0:0\d\) +[+┘]"); self.assertRegex(out, r"l0\s+\S\s+waiting"); self.assertNotIn("w.lock", out)
            self.assertFalse(os.path.exists(lock))
    def test_the_wallet_wait_is_printed_only_without_the_live_view(self):
        line = r"\d\d:\d\d:\d\d the wallet is in use by another program; waiting up to 0:03"; lock = os.path.join(self.d, "w.lock"); os.mkdir(lock); self.one_line()
        wait = ("--wallet-lock", lock, "--wait", "3", "--max-waits", "1")
        for extra in ((), ("--live",)): self.assertRegex(self.run_tool("ok", *wait, *extra).stdout, line)      # no terminal: the only notice, also with --live
        rc, out = on_pty([sys.executable, TOOL, "--db", self.db, "run", self.jobs, "--keystore", "k.json", "--cli", self.cli, "--indexer", self.ix, "--rpc",
                          "http://127.0.0.1:9", *wait], env=dict(os.environ, FAKE_MODE="ok", FAKE_LOG=self.log))
        self.assertEqual(rc, 0); self.assertRegex(out, line); self.assertNotIn("WAITING", out)                # a terminal without --live
        for extra in (("--plain",), ()):                             # the stdlib view, then Rich if it is installed
            rc, out = self.live_run("ok", *wait, *extra)
            self.assertEqual(rc, 0); self.assertNotIn("waiting up to", out); self.assertIn("another program is using this wallet", out)
            self.assertNotRegex(out, r"\d\d:\d\d:\d\d the wallet was still in use"); self.assertIn("DONE: the wallet was still in use: stopping", out)
        self.assertEqual(self.states(), []); self.assertTrue(os.path.exists(lock))
    def test_the_live_view_prints_what_it_does_not_show(self):
        with open(self.jobs, "a") as f: f.write(json.dumps({"id": "big", "prompt": "x" * 40000, "max_tokens": 200}) + "\n")
        for extra in (("--plain",), ()):
            [os.remove(f) for f in (self.db, self.db + "-wal", self.db + "-shm") if os.path.exists(f)]
            rc, out = self.live_run("fail", "--tries", "1", *extra); self.assertEqual(rc, 0)
            self.assertRegex(out, r"\d\d:\d\d:\d\d skip big: "); self.assertRegex(out, r"\d\d:\d\d:\d\d l0: failed ")       # the reasons, in full
            self.assertNotRegex(out, r"\d\d:\d\d:\d\d l0: 1 tries used")
    def test_wallet_lock_is_held_in_session_and_freed_on_ctrl_c_and_hangup(self):
        import signal
        lock = os.path.join(self.d, "w.lock")
        for sig, rc in ((signal.SIGINT, 130), (signal.SIGHUP, 129)):
            [os.remove(f) for f in (self.db, self.db + "-wal", self.db + "-shm") if os.path.exists(f)]
            p = self.start_sleeping_run("--wallet-lock", lock); self.assertTrue(os.path.isdir(lock))
            p.send_signal(sig); p.communicate(timeout=20); self.assertEqual(p.returncode, rc); self.assertFalse(os.path.exists(lock))
            self.assertEqual(self.states(), [("l0", "opening")])
    def test_wallet_lock_of_another_program_is_never_removed(self):
        lock = os.path.join(self.d, "w.lock"); os.mkdir(lock); self.one_line()
        p = self.run_tool("ok", "--wallet-lock", lock)               # --wait 0: gives up at once
        self.assertEqual(p.returncode, 0); self.assertIn("the wallet was still in use: stopping", p.stdout)
        rc, out = self.live_run("ok", "--wallet-lock", lock, keys=b"\x03", when=self.waiting)
        self.assertEqual(rc, 130); self.assertIn("nothing was in session", out)
        self.assertTrue(os.path.isdir(lock)); self.assertEqual((self.calls(), self.states()), ([], []))
        self.run_tool("ok", "--wallet-lock", lock, "--dry-run"); self.assertIn("dry run: would open", self.status_row()["note"])   # no wait
    def test_wallet_lock_is_not_awaited_when_nothing_is_left_to_pay(self):
        lock = os.path.join(self.d, "w.lock"); self.one_line(); self.run_tool("ok"); os.mkdir(lock)
        self.assertIn("l0: done", self.run_tool("ok", "--wallet-lock", lock).stdout); self.assertEqual(self.status_row()["stop_reason"], "end of the job file")
        p = self.run_tool("ok", "--wallet-lock", os.path.join(self.d, "none", "w.lock")); self.assertIn("--wallet-lock: the folder", p.stderr)

    def test_a_run_that_waits_shows_no_old_status_and_still_opens_the_lines(self):
        lock = os.path.join(self.d, "w.lock"); self.run_tool("fail", "--tries", "1"); self.assertEqual(self.states(), [(f"l{i}", "failed") for i in range(3)])
        c = sqlite3.connect(self.db); c.execute("UPDATE attempts SET ts=ts-3600, end_ts=end_ts-3600"); c.commit(); rows = lambda: c.execute("SELECT * FROM attempts").fetchall(); before = rows(); os.mkdir(lock)
        for extra in (("--plain",), ()):                             # the stdlib view, then Rich if it is installed
            t = []; drawn = lambda: self.waiting() and (t.append(time.time()) or t[-1] - t[0] > 1.5)         # the view redraws once a second
            rc, out = self.live_run("ok", "--tries", "2", "--wallet-lock", lock, *extra, keys=b"\x03", when=drawn); self.assertEqual(rc, 130)
            self.assertRegex(out, r"l0\s+\S\s+waiting\s+1/2"); self.assertRegex(out, r"l1\s+\S\s+queued\s+1/2"); self.assertIn("0 of 3 lines finished", out); self.assertIn("earlier try failed: boom", out)
            self.assertIn("DONE: interrupted (Ctrl-C)", out); self.assertNotRegex(out, r"\S\s+failed\s+1/2|\d failed|[1-3] of 3 lines"); self.assertEqual(rows(), before)                 # also once it is stopped
        os.rmdir(lock); self.run_tool("ok", "--tries", "2"); self.assertEqual(self.states()[3:], [(f"l{i}", "settled") for i in range(3)]); c.close()

    # ---------- the keys of the live view: k asks for the wallet, c clears the LOG ----------
    def term(self, *extra, mode="ok", **io_):
        [os.remove(f) for f in (self.db, self.db + "-wal", self.db + "-shm", self.log) if os.path.exists(f) and not io_.pop("keep", False)]
        return Term([sys.executable, TOOL, "--db", self.db, "run", self.jobs, "--keystore", "k.json", "--cli", self.cli, "--indexer", self.ix,
                     "--rpc", "http://127.0.0.1:9", "--gap", "0", "--live", *extra], dict(os.environ, FAKE_MODE=mode, FAKE_LOG=self.log), **io_)
    VIEWS = (("--plain",), ()) if HAVE_RICH else (("--plain",),)     # the stdlib view, then Rich
    def test_k_asks_the_other_program_for_the_wallet(self):
        lock = os.path.join(self.d, "w.lock"); ask = os.path.join(self.d, "other.stop"); self.one_line()
        for extra in self.VIEWS:
            os.mkdir(lock); t = self.term("--wallet-lock", lock, "--wallet-stop-file", ask, *extra)
            s = t.until(r"k  ask for the wallet   +c  clear the log"); self.assertRegex(s, r"another program is using this wallet; starts when it finishes \((◷ )?0:0\d\)"); self.assertIn("k asks the other program to finish", s)
            self.assertFalse(os.path.exists(ask)); t.type(b"k")
            s = t.until(r"k  asked for the wallet   +c  clear the log"); self.assertTrue(os.path.exists(ask))
            self.assertRegex(s, r"asked the other program at \d\d:\d\d:\d\d; it is finishing its sessions"); count = lambda: [int(x) for x in re.findall(r"finishes \((?:◷ )?0:(\d\d)\)", t.text())]
            first = count()[-1]; Path(ask).write_text("theirs"); t.type(b"kK"); t.until(lambda: max(count(), default=0) > first + 1)      # a second press changes nothing, and the count goes on
            self.assertNotIn("k asks", t.text()); self.assertEqual(Path(ask).read_text(), "theirs")
            os.remove(ask); t.type(b""); t.until(r"k  ask for the wallet"); t.type(b"k"); t.until(r"k  asked for the wallet")      # it started again: ask again
            self.assertEqual(self.calls(), []); self.assertNotIn("other.stop", t.raw.decode(errors="replace"))
            self.assertNotIn("other.stop", "\n".join(sqlite3.connect(self.db).iterdump())); os.rmdir(lock)      # the other program is done
            rc, after = t.end(); self.assertEqual((rc, after), (0, t.before)); self.assertEqual(self.states(), [("l0", "settled")])
            self.assertTrue(os.path.exists(ask)); os.remove(ask)      # its file, never removed by the run
    def test_a_wallet_asked_for_before_the_start_is_shown_as_asked_from_the_first_frame(self):
        lock = os.path.join(self.d, "w.lock"); ask = os.path.join(self.d, "other.stop"); self.one_line()
        for extra in self.VIEWS:
            os.mkdir(lock); Path(ask).touch(); t = self.term("--wallet-lock", lock, "--wallet-stop-file", ask, *extra)
            s = t.until(r"k  asked for the wallet   +c  clear the log"); self.assertRegex(s, r"finishes \((◷ )?0:0[01]\)"); at = time.strftime("%H:%M:%S", time.localtime(os.stat(ask).st_mtime))
            self.assertIn(f"asked the other program at {at}; it is finishing its sessions", s)        # when that program was asked, whoever did it
            t.until(r"finishes \((◷ )?0:0[2-9]\)"); self.assertNotIn("k asks", t.text()); self.assertNotIn("ask for the wallet", t.text())
            os.remove(ask); t.until(r"k  ask for the wallet"); self.assertIn("k asks the other program to finish", t.text())      # it started again
            os.rmdir(lock); self.assertEqual(t.end(), (0, t.before)); self.assertEqual(self.states(), [("l0", "settled")]); self.assertFalse(os.path.exists(ask))
    def npx(self, stubborn=False):
        """A --cli that works like npx: a small program that starts the real CLI as its own child. -> (the command, the file with the child's pid)"""
        pid = os.path.join(self.d, "cli.pid"); sh = os.path.join(self.d, "npx.sh"); trap = "trap '' TERM; " if stubborn else ""
        Path(sh).write_text(f"{trap}{sys.executable} {self.cli.split()[-1]} \"$@\" &\necho $! > {pid}\nwait\n"); return f"sh {sh}", pid
    def gone(self, pidfile):
        pid = int(Path(pidfile).read_text()); os.remove(pidfile)
        for _ in range(60):
            try: os.kill(pid, 0); __import__("time").sleep(0.05)
            except ProcessLookupError: return True
        os.kill(pid, 9); return False
    def test_nothing_of_the_cli_is_left_when_a_run_stops(self):
        """Ctrl-C, a closed terminal and a kill: the CLI under npx ends too, and only then is the wallet free. The line stays held."""
        import signal
        lock = os.path.join(self.d, "w.lock"); self.one_line(); self.cli, pid = self.npx()
        for sig, rc in ((signal.SIGINT, 130), (signal.SIGHUP, 129), (signal.SIGTERM, 143)):
            [os.remove(f) for f in (self.db, self.db + "-wal", self.db + "-shm") if os.path.exists(f)]
            p = self.start_sleeping_run("--wallet-lock", lock); self.wait_file(pid); self.assertTrue(os.path.isdir(lock))
            p.send_signal(sig); p.communicate(timeout=20); self.assertEqual(p.returncode, rc); self.assertTrue(self.gone(pid), sig)
            self.assertFalse(os.path.exists(lock), sig); self.assertEqual(self.states(), [("l0", "opening")])
        [os.remove(f) for f in (self.db, self.db + "-wal", self.db + "-shm") if os.path.exists(f)]
        t = self.term("--wallet-lock", lock, "--plain", mode="sleep"); t.until(" in session on "); self.wait_file(pid); t.kill(signal.SIGTERM)      # the same with the live view
        self.assertEqual(t.end(), (143, t.before)); self.assertTrue(self.gone(pid)); self.assertFalse(os.path.exists(lock))
    def test_nothing_of_the_cli_is_left_after_the_time_limit(self):
        import time
        f = load_tool()
        os.environ.update(FAKE_MODE="sleep", FAKE_LOG=self.log); self.addCleanup(lambda: [os.environ.pop(k, None) for k in ("FAKE_MODE", "FAKE_LOG")])
        for stubborn, grace in ((False, 10), (True, .5)):      # one that ignores the request is forced
            cmd, pid = self.npx(stubborn); t0 = time.monotonic(); stop = f.stop_group
            with unittest.mock.patch.object(f, "stop_group", lambda p: stop(p, grace)), self.assertRaises(subprocess.TimeoutExpired):
                f.run_cli(cmd.split() + ["session", "run", "--miner", "5Miner", "--model", "m", "--prompt", "x", "--max-flop", "1"], 1.5)
            self.assertTrue(self.gone(pid), stubborn); self.assertLess(time.monotonic() - t0, 8)
    def wait_file(self, path):
        for _ in range(100):
            if os.path.exists(path) and Path(path).read_text().strip(): return
            __import__("time").sleep(0.05)
        self.fail(f"no {path}")
    def test_k_does_nothing_without_a_stop_file_or_a_wait(self):
        lock = os.path.join(self.d, "w.lock"); ask = os.path.join(self.d, "other.stop"); self.one_line(); os.mkdir(lock)
        t = self.term("--wallet-lock", lock, "--plain"); s = t.until(r"c  clear the log"); self.assertNotIn("the wallet  ", s); t.type(b"k")
        self.assertNotIn("k asks", t.until(r"another program is using this wallet; starts when it finishes \(0:0[2-9]\)")); cpu = self.cpu(t.pid); time.sleep(1); self.assertLess(self.cpu(t.pid) - cpu, 0.5)
        os.rmdir(lock); self.assertEqual(t.end()[0], 0)
        t = self.term("--wallet-lock", lock, "--wallet-stop-file", ask, "--plain", mode="sleep"); t.until(" in session on "); t.type(b"k"); s = t.until(r"(?s)(TIME USED.*){3}")
        self.assertNotRegex(s, "for the wallet"); t.type(b"\x03"); self.assertEqual(t.end()[0], 130); self.assertFalse(os.path.exists(ask))
        os.mkdir(lock); os.chmod(self.d, 0o500)                       # the folder can't be written any more: say so, and go on waiting
        try: keys = load_tool().Keys(ask); keys.ask.set(); self.assertEqual(keys.request(), "could not ask the other program (PermissionError)")
        finally: os.chmod(self.d, 0o700)
        self.assertIsNone(load_tool().Keys(ask).request())
    def cpu(self, pid):
        m, s = subprocess.run(["ps", "-o", "time=", "-p", str(pid)], capture_output=True, text=True, env=dict(os.environ, LC_ALL="C")).stdout.strip().split(":")[-2:]; return int(m) * 60 + float(s)
    def test_the_stop_file_option_is_checked_at_the_start(self):
        lock = os.path.join(self.d, "w.lock")
        for args, why in ((("--wallet-stop-file", lock), "needs --wallet-lock"), (("--wallet-lock", lock, "--wallet-stop-file", self.d), "--wallet-stop-file: it is a folder"),
                          (("--wallet-lock", lock, "--wallet-stop-file", os.path.join(self.d, "none", "x")), "--wallet-stop-file: it is a folder, or the folder that")):
            p = self.run_tool("ok", *args); self.assertEqual(p.returncode, 1); self.assertIn(why, p.stderr); self.assertFalse(os.path.exists(self.db))
        self.one_line(); p = self.run_tool("ok", "--wallet-lock", lock, "--wallet-stop-file", os.path.join(self.d, "s")); self.assertEqual((p.returncode, self.states()), (0, [("l0", "settled")]))
    def files(self): return {f: Path(f).read_bytes() for f in (self.db, self.db + "-wal") if os.path.exists(f)}
    def test_c_clears_the_log_of_a_run_and_never_the_ledger(self):
        for extra in self.VIEWS:
            with open(self.jobs, "w") as f: f.write(json.dumps({"id": "l0", "prompt": "Summarise: " + "text " * 100}) + "\n")
            [os.remove(f) for f in (self.db, self.db + "-wal", self.db + "-shm") if os.path.exists(f)]; self.run_tool("ok")
            with open(self.jobs, "a") as f: f.write(json.dumps({"id": "l1", "prompt": "Summarise: " + "text " * 100}) + "\n")
            t = self.term(*extra, mode="sleep", keep=True); t.until(r"(?s)LOG  from the ledger.*l1  opened on.*c  clear the log"); before = self.files(); rows = list(sqlite3.connect(self.db).iterdump())
            t.type(b"c"); s = t.until(r"(?s)log cleared on this screen; the ledger keeps every entry.*stop the run"); s = s[s.rindex("LOG  from the ledger"):]
            self.assertNotIn("opened on", s.split("INFO")[0]); self.assertNotIn("l0  settled", s)
            time.sleep(1.2); self.assertEqual(self.files(), before); self.assertEqual(list(sqlite3.connect(self.db).iterdump()), rows)       # byte for byte
            t.type(b"\x03"); rc, after = t.end(); self.assertEqual((rc, after), (130, t.before)); self.assertEqual(self.states(), [("l0", "settled"), ("l1", "opening")])
            n = len(self.calls()); self.run_tool("ok"); self.assertEqual((len(self.calls()), self.states()), (n, [("l0", "settled"), ("l1", "opening")]))      # still never paid twice
    def test_c_clears_the_log_in_watch_and_never_the_ledger(self):
        self.mixed_ledger(); before = self.ledger_bytes()
        for extra in self.VIEWS:
            t = Term([sys.executable, TOOL, "watch", "--db", self.db, *extra]); t.until(r"(?s)l2  opened on.*q  quit   +c  clear the log")
            t.type(b"c"); s = t.until(r"(?s)log cleared on this screen.*q  quit"); self.assertNotIn("l2  opened on", s[s.rindex("LOG  "):])
            t.type(b"q"); rc, after = t.end(); self.assertEqual((rc, after), (0, t.before)); self.assertEqual(self.ledger_bytes(), before)
    def test_the_terminal_gets_its_settings_back(self):
        import signal
        lock = os.path.join(self.d, "w.lock"); self.one_line()
        for extra in self.VIEWS:
            t = self.term(*extra); self.assertEqual(t.end(), (0, t.before)); self.assertIn(b"\x1b[?25h", t.raw)                 # the normal end
            for how, rc in (("ctrl-c", 130), ("error", 1), (signal.SIGTERM, 143), (signal.SIGHUP, 129), ("waiting", 143)):
                if how == "waiting": os.mkdir(lock)
                t = self.term(*extra, *(("--wallet-lock", lock) if how == "waiting" else ()), mode="sleep"); t.until("WAITING" if how == "waiting" else " in session on "); t.until("clear the log")
                self.assertTrue(t.cbreak(), how)                       # no echo, no Enter needed, and Ctrl-C still a signal
                if how == "ctrl-c": t.type(b"\x03")
                elif how == "error":                                  # the ledger breaks under the run
                    c = sqlite3.connect(self.db); c.execute("DROP TABLE attempts"); c.close(); subprocess.run(["pkill", "-P", str(t.pid)])
                else: t.kill(signal.SIGTERM if how == "waiting" else how)
                self.assertEqual(t.end(), (rc, t.before), (extra, how)); self.assertIn(b"\x1b[?25h", t.raw, (extra, how))       # the settings, and the cursor
                if how == "waiting": self.assertTrue(os.path.isdir(lock)); os.rmdir(lock)
        for how, rc in ((b"q", 0), (b"\x03", 0), (signal.SIGTERM, -signal.SIGTERM)):
            t = Term([sys.executable, TOOL, "watch", "--db", self.db, "--plain"]); t.until("clear the log"); self.assertTrue(t.cbreak())
            t.type(how) if isinstance(how, bytes) else t.kill(how); self.assertEqual(t.end(), (rc, t.before), how)
    def test_no_keys_without_a_terminal_to_type_in_or_in_the_background(self):
        self.one_line(); t = self.term("--plain", stdin=subprocess.DEVNULL); s = t.until("DONE: end of the job file"); self.assertNotIn("clear the log", s); self.assertEqual(t.end(), (0, t.before))
        cmd = [sys.executable, TOOL, "--db", self.db, "run", self.jobs, "--keystore", "k.json", "--cli", self.cli, "--indexer", self.ix, "--rpc", "http://127.0.0.1:9", "--gap", "0", "--live", "--plain"]
        os.remove(self.db); t = Term(["bash", "-mc", '"$@" & wait $!', "bash", *cmd], dict(os.environ, FAKE_MODE="ok", FAKE_LOG=self.log))     # touching the terminal would stop it
        self.assertEqual(t.end(), (0, t.before)); self.assertEqual(self.states(), [("l0", "settled")])

    # ---------- `run` prints exactly what floponce 0.1 printed (unattended jobs parse it) ----------
    def seeded_run(self, d, mode, jobs, *extra, tool=TOOL):
        """One `run` with random seeded, so the miner picks match between versions."""
        code = "import random, runpy, sys; random.seed(7); sys.argv = sys.argv[1:]; runpy.run_path(sys.argv[0], run_name='__main__')"
        env = dict(os.environ, FAKE_MODE=mode, FAKE_LOG=os.path.join(d, "calls"))
        return subprocess.run([sys.executable, "-c", code, tool, "--db", os.path.join(d, "l.db"), "run", jobs, "--keystore", "k.json",
                               "--password-env", "FAKE_PW", "--cli", self.cli, "--indexer", self.ix, "--rpc", "http://127.0.0.1:9",
                               "--gap", "0", "--wait", "0", "--max-waits", "0", *extra], env=env, capture_output=True, text=True)
    def transcript(self, tool=TOOL, extra=(), drop=""):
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
                err = p.stderr.replace(drop, "", 1) if drop else p.stderr
                out += [f"## {name}: {mode} {' '.join(args)}", f"rc {p.returncode}", "-- stdout", p.stdout.rstrip("\n"), "-- stderr", err.rstrip("\n")]
        t = "\n".join(out) + "\n"
        t = re.sub(r"(?m)^\d\d:\d\d:\d\d ", "HH:MM:SS ", t).replace(self.d, "<D>")
        t = re.sub(r"127\.0\.0\.1:(?!9\b)\d+", "127.0.0.1:PORT", t); return re.sub(r"\[Errno \d+\]", "[Errno N]", t)
    def test_run_output_unchanged(self):
        got = self.transcript()
        if os.environ.get("FLOPONCE_WRITE_GOLDEN"): Path(GOLDEN).write_text(got)
        self.assertEqual(got, Path(GOLDEN).read_text())

ME, SEEN = "5WalletOfThisRun", "0x" + "a" * 64
class Explorer(http.server.BaseHTTPRequestHandler):
    """A block explorer that lists, next to this run's channel, the ones that are not it."""
    def do_GET(self):
        if "/events" in self.path: return self.events()
        self.server.asked.append((self.path, str(self.headers))); kind = self.server.kind; miner = self.path.split("miner=")[-1]; t = int(time.time() * 1000)
        row = lambda agent, ch, at, m=miner: dict(agent=agent, miner=m, channelId=ch, openedAt=at, status="open")
        rows = [row("5SomebodyElse", "0x" + "1" * 64, t + 9000), row(ME, "0x" + "2" * 64, t - 60000), row(ME, "0x" + "3" * 64, t + 9000, "5OtherMiner"), row(ME, "0x4\x1b]8;;", t + 9000),
                row(ME, "0x" + "5" * 64, None), row(ME, SEEN, t), row(ME, "0x" + "6" * 64, t + 50)]
        if kind == "late" and len(self.server.asked) < 2: rows = rows[:5]
        if kind == "one": rows = rows[:6]                  # only one that can be this run's
        if kind == "new": rows = [row(ME, f"0x{len(self.server.asked):064x}", t)]
        how, _, s = kind.partition(":"); time.sleep(6 if kind == "hangs" else float(s) if how == "slow" else 0)
        body = {"garbage": "<html>", "list": "[1]", "odd": json.dumps({"data": [None, 7]}), "none": json.dumps({"data": rows[:5]})}.get(kind, json.dumps({"data": rows}))
        try:
            if kind == "headers": [(self.wfile.write(x.encode()), self.wfile.flush(), time.sleep(.2)) for x in "HTTP/1.0 200 OK\r\nX-Slow: " + "x" * 20]; return
            self.send_response(500 if kind == "error" else 200); self.end_headers(); body = body.encode(); n = len(body) // 10 + 1
            if kind == "trickle": [(self.wfile.write(body[i:i + 1]), self.wfile.flush(), time.sleep(.2)) for i in range(25)]; return
            for i in range(0, len(body), n): self.wfile.write(body[i:i + n]); self.wfile.flush(); time.sleep(float(s) / 10 if how == "drip" else 0)      # never silent for long
        except OSError: pass                              # the run was over first
    def events(self):
        """The events of one channel: what `fates` says for this question, and for every one after the last."""
        x = self.server; x.events.append((time.monotonic(), self.path)); how = (x.fates or ["open"])[min(len(x.events), len(x.fates or [1])) - 1]; ch = self.path.split("/")[3]
        row = lambda e, final=True, ch=ch: dict(event="computeChannel." + e, observationHead="finalized" if final else "best", extrinsicHash="0xpaid", data=dict(channelId=ch, **({"escrow": "700,000"} if e == "ChannelOpened" else {"refunded": "300,000" if how == "part" else "700,000"} if e == "TimedOutRefunded" else {})))
        rows = [row("ChannelOpened"), *(row(w.rstrip("~"), not w.endswith("~")) for w in how.split("+") if w in self.WORDS for w in [self.WORDS[w]])]
        if how == "stranger": rows = [row("ChannelOpened"), row("CapacityReservationDropped", ch="0x" + "7" * 64)]
        if how == "full": rows = [row("ChannelOpened"), row("CapacityReservationDropped")] + [row("Other")] * 48     # a page that can hide the evidence
        if how == "nothing": rows = []
        try: self.send_response(503 if how == "down" else 200); self.end_headers(); self.wfile.write(b"<html>" if how == "garbage" else json.dumps({"data": [None] if how == "odd" else rows}).encode())
        except OSError: pass
    WORDS = dict(drop="CapacityReservationDropped", best="CapacityReservationDropped~", back="TimedOutRefunded", back_="TimedOutRefunded~", part="TimedOutRefunded", work="SessionEvidenceRegistered", work_="SessionEvidenceRegistered~", paid="Settled", paid_="Settled~")
    def log_message(self, *a): pass

# `run` with another explorer, its questions after .1 s, and a time limit of a few seconds for the CLI
EXPLORED = """import importlib.util, random, sys
s = importlib.util.spec_from_file_location("floponce", sys.argv[1]); f = importlib.util.module_from_spec(s); s.loader.exec_module(f); random.seed(7)
f.EXPLORER, f.LOOK_AT, f.ASK, f.LAST_LOOK, limit, run = sys.argv[2], (.1,), 1.6, 2, float(sys.argv[3]), f.run_cli; f.run_cli = lambda cmd, _, *gone: run(cmd, limit, *gone); f.CHECK, f.GRACE, f.AGAIN = .2, .6, .3; import os; f.RECHECK = float(os.environ.get("RECHECK", 300))
sys.argv = sys.argv[3:]; f.main()"""
class E(unittest.TestCase):
    """The channel of the session that runs, from the block explorer."""
    @classmethod
    def setUpClass(cls):
        cls.srv = http.server.HTTPServer(("127.0.0.1", 0), H); threading.Thread(target=cls.srv.serve_forever, daemon=True).start(); cls.ix = f"http://127.0.0.1:{cls.srv.server_port}"
        cls.ex = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Explorer); cls.ex.daemon_threads = True; cls.ex.asked, cls.ex.kind, cls.ex.events, cls.ex.fates = [], "ok", [], []
        threading.Thread(target=cls.ex.serve_forever, daemon=True).start(); cls.url = f"http://127.0.0.1:{cls.ex.server_port}"
    @classmethod
    def tearDownClass(cls):
        for x in (cls.srv, cls.ex): x.shutdown(); x.server_close()
    def setUp(self):
        self.ex.asked.clear(); self.ex.kind = "ok"; self.ex.events.clear(); self.ex.fates = []; self.new()
    def new(self):
        self.d = tempfile.mkdtemp(); self.db, self.log, self.jobs, self.reg, self.key = (os.path.join(self.d, x) for x in ("l.db", "calls", "jobs.jsonl", "reg.db", "key.json"))
        Path(self.d, "cli").write_text(FAKE); Path(self.jobs).write_text(json.dumps({"id": "l0", "key": "k#1", "prompt": "Summarise: " + "text " * 100}) + "\n")
        Path(self.key).write_text(json.dumps({"address": ME, "encoded": "SECRET", "meta": {}}))
    def start(self, mode="ok", *extra, wait=.5, limit=20, url=None, recheck=300):
        return subprocess.Popen([sys.executable, "-c", EXPLORED, TOOL, url or self.url, str(limit), "--db", self.db, "run", self.jobs, "--keystore", self.key, "--cli", f"{sys.executable} {self.d}/cli",
                                 "--indexer", self.ix, "--rpc", "http://127.0.0.1:9", "--gap", "0", "--wait", "0", "--max-waits", "0", "--max-misses", "2", "--registry", self.reg, *extra],
                                env=dict(os.environ, FAKE_MODE=mode, FAKE_LOG=self.log, FAKE_WAIT=str(wait), RECHECK=str(recheck)), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    def run_(self, *a, **k):
        p = self.start(*a, **k); out, err = p.communicate(timeout=30); self.assertNotIn("Traceback", err); self.assertNotIn(ME, out + err)
        return p.returncode, re.sub(r"(?m)^\d\d:\d\d:\d\d ", "", out), err
    def rows(self, db=None, what="state, channel"):
        c = sqlite3.connect(db or self.db); r = c.execute(f"SELECT {what} FROM {'work' if db else 'attempts'}").fetchall(); c.close(); return r
    def calls(self): return Path(self.log).read_text().split() if os.path.exists(self.log) else []
    def tool(self, *a): return subprocess.run([sys.executable, TOOL, "--db", self.db, *a], capture_output=True, text=True).stdout
    def test_the_run_learns_its_channel_while_the_session_runs(self):
        p = self.start(wait=3)
        for _ in range(100):
            if os.path.exists(self.db) and os.path.exists(self.log) and (r := self.rows()) and r[0][1]: break
            time.sleep(.05)
        self.assertEqual(self.rows(), [("opening", SEEN)]); self.assertIsNone(p.poll())                   # of the seven channels in the answer, the first one that this run opened
        p.communicate(timeout=20); self.assertEqual(self.rows(), [("settled", "0xabc")])                   # the CLI has the last word
        (path, headers), = self.ex.asked; self.assertEqual(path, f"/api/compute-channels?limit=100&miner={self.calls()[0]}")          # one question, about the miner
        for private in (ME, "SECRET", "key.json", "Summarise"): self.assertNotIn(private, path + headers)
        self.assertIn("User-Agent: floponce/0.1\n", headers)
    GAVE_UP = [("unknown", SEEN, "the miner gave up this session before it did any work; its escrow stays locked until its refund is claimed")]
    def test_a_session_that_the_miner_gave_up_is_stopped_and_held(self):
        self.ex.kind, self.ex.fates = "one", ["open", "drop"]; t0 = time.monotonic(); rc, out, _ = self.run_("sleep"); took = time.monotonic() - t0
        self.assertEqual((rc, self.rows(what="state, channel, detail"), len(self.calls())), (0, self.GAVE_UP, 1)); self.assertLess(took, 12)      # not the 20 s limit, and not tried again
        self.assertEqual(self.rows(self.reg, "state"), [("unknown",)]); at = [t for t, _ in self.ex.events]; self.assertGreaterEqual(at[2] - at[1], .6); self.assertEqual(len(at), 4)      # open, gave up, gave up after the grace; then once: not paid
        self.assertEqual({p for _, p in self.ex.events}, {f"/api/compute-channels/{SEEN}/events?limit=50"}); self.assertEqual(subprocess.run(["pgrep", "-f", self.d + "/cli"], capture_output=True).returncode, 1)      # nothing of the CLI is left
        self.assertEqual(self.run_("ok")[0], 0); self.assertEqual(len(self.calls()), 1); self.assertIn("marked failed", self.tool("resolve", "l0", "--retry")); self.ex.fates = []      # held until somebody says so
        Path(self.jobs).write_text("".join(json.dumps({"id": f"l{i}", "prompt": "Summarise: " + "text " * 100}) + "\n" for i in (1, 2))); self.ex.kind, self.ex.fates = "new", ["drop"]; self.run_("sleep")
        self.assertEqual(len(self.calls()), 3); self.assertEqual([r[0] for r in self.rows()], ["failed", "unknown", "unknown"])                # and the next line gets its turn
    def test_only_a_final_drop_without_any_work_stops_the_cli(self):
        f = load_tool(); f.EXPLORER, f.CHECK, f.GRACE, f.ASK = self.url, .02, .06, 1.6
        for fates, gone in ((["drop"], True), (["open", "open", "drop"], True), (["drop", "down", "drop"], True), (["drop", "nothing", "drop", "open"], True), (["down", "drop", "open"], False), (["drop", "work+drop"], False), (["work+drop"], False), (["drop", "drop+work_"], False), (["drop", "drop+paid_"], False), (["drop", "drop+paid"], False), (["best"], False),
                            (["drop", "open"] * 6 + ["open"], False), (["drop", "stranger"], False), (["stranger"], False), (["full"], False), (["nothing"], False), (["down"], False), (["garbage"], False), (["odd"], False), (["drop", "down"], False), (["open"], False)):
            self.ex.events.clear(); self.ex.fates = fates; look = f.Lookup(self.db, 1, "5M", None); look.channel = SEEN; w = threading.Thread(target=look.watch); w.start(); w.join(.4); look.over.set(); w.join(5)
            self.assertEqual(look.gone.is_set(), gone, fates); self.assertGreaterEqual(len(self.ex.events), 3 if "down" in fates or gone and len(fates) > 1 else 2, fates)
        for fates in (["drop", "work+drop"], ["down"]):                                                          # a whole run: the CLI ends by itself, with its reply
            self.setUp(); self.ex.kind, self.ex.fates = "one", fates; self.run_("ok", wait=1.8); self.assertEqual((self.rows(what="state, channel, detail"), len(self.calls())), ([("settled", "0xabc", "settled")], 1), fates); self.assertGreaterEqual(len(self.ex.events), 2, fates)
        self.setUp(); self.ex.kind, self.ex.fates = "one", ["drop", "down", "drop"]; self.run_("sleep"); self.assertEqual(self.rows(what="state, channel, detail"), self.GAVE_UP)      # a failed question only delays
        self.setUp(); self.ex.fates = ["drop"]; self.run_("ok", wait=1.8); self.assertEqual((self.rows(what="detail"), self.ex.events), ([("settled",)], []))        # two channels that could be ours: none is sure enough
    def test_the_state_of_the_channel_is_saved_while_the_session_runs(self):
        chain = lambda: self.rows(what="(SELECT chain FROM run_status), state") if os.path.exists(self.db) else []
        def wait(p, want):
            for _ in range(160):
                try: got = chain()
                except sqlite3.OperationalError: got = None
                if got == want: return
                time.sleep(.02)
            p.kill(); self.fail(f"{got} instead of {want}")
        self.ex.kind, self.ex.fates = "one", ["open", "drop", "open", "paid"]; p = self.start("ok", wait=3); wait(p, [("open", "opening")]); wait(p, [("paid", "opening")]); p.communicate(timeout=20); self.assertEqual(self.rows(), [("settled", "0xabc")])
        f = load_tool(); look = f.Lookup(self.db, 1, "5M", None); look.tell("open"); self.assertEqual(chain(), [("paid", "settled")])                  # a late answer changes nothing
    def test_without_a_channel_or_the_explorer_the_session_goes_on(self):
        for kind, extra, url in (("none", (), None), ("error", (), None), ("one", ("--no-explorer",), None), ("one", (), "http://127.0.0.1:9")):
            self.setUp(); self.ex.kind, self.ex.fates = kind, ["drop"]; rc, _, _ = self.run_("ok", *extra, wait=1.2, url=url); self.assertEqual((rc, self.rows(what="state, detail"), self.ex.events), (0, [("settled", "settled")], []), kind)
    def test_a_reply_at_the_last_moment_still_counts(self):
        Path(self.d, "cli").write_text(FAKE.replace('elif mode == "sleep": import time; time.sleep(60)', 'elif mode == "sleep":\n    import signal\n    def last(*a): print(json.dumps({"reply": "A summary. " * 200, "channel": "0xabc", "settle_tx": "0xdef"}), flush=True); os._exit(0)\n    signal.signal(signal.SIGTERM, last); time.sleep(60)'))
        self.ex.kind, self.ex.fates = "one", ["drop"]; self.run_("sleep"); self.assertEqual(self.rows(what="state, channel, settle_tx, detail"), [("settled", "0xabc", "0xdef", "settled")])
    PAID = r" paid, but no reply received|earlier run: paid, no reply received"      # the second, if a later run has begun since (in the same second it can't be told)
    def test_a_session_paid_on_the_chain_is_never_held_or_paid_again(self):
        ch = "0x" + "9" * 64; paid = [("settled", ch, "0xpaid", None, "paid on the chain, but no reply received")]; what = "state, channel, settle_tx, reply, detail"
        for fates, n in ((["paid"], 1), (["open", "paid"], 2), (["down", "paid"], 2), (["paid_", "work+paid"], 2)):
            self.setUp(); self.ex.fates = fates; rc, out, _ = self.run_("errchannel", wait=0); self.assertEqual((rc, self.rows(what=what), self.rows(self.reg, "state"), len(self.ex.events)), (0, paid, [("settled",)], n), fates)
            seen = self.tool("watch", "--once"); self.assertIn("paid, but no reply received", seen); self.assertIn("paid   no reply received", re.sub(" {3,}", "   ", seen))
            self.run_("ok"); self.assertEqual(len(self.calls()), 1); self.assertNotIn("HELD", self.tool("status")); self.assertRegex(self.tool("watch", "--once"), self.PAID)
        for fates, n in ((["open"], 2), (["paid_"], 2), (["down"], 2), (["garbage"], 2), (["drop"], 1), (["stranger"], 2)):
            self.setUp(); self.ex.fates = fates; self.run_("errchannel", wait=0); self.assertEqual((self.rows(), self.rows(self.reg, "state"), len(self.ex.events)), ([("unknown", ch)], [("unknown",)], n), fates)
            self.run_("ok"); self.assertEqual(len(self.calls()), 1)
            if fates == ["open"]: self.tool("resolve", "l0", "--settled", "--registry", self.reg); self.assertRegex(self.tool("watch", "--once"), self.PAID); self.assertNotIn("reply accepted", self.tool("watch", "--once"))      # by hand: the same
        self.setUp(); self.ex.fates = ["paid"]; self.run_("errchannel", "--no-explorer", wait=0); self.assertEqual((self.rows(), self.ex.events), ([("unknown", ch)], []))
    CH = "0x" + "9" * 64
    def hold(self, mode="errchannel", *extra, **k):
        self.setUp(); self.ex.fates = ["open"]; self.run_(mode, *extra, wait=0, **k); self.assertEqual(self.rows()[0][0], "unknown"); self.ex.events.clear()
    def test_the_next_run_asks_how_a_held_line_ended(self):
        """Paid: done. The whole escrow back: it runs again, also with one try. All else, and no answer: it stays held."""
        for fates, state, keys, calls in ((["paid"], ["settled"], "settled", 1), (["back"], ["refunded", "settled"], "settled", 2), (["back_"], ["unknown"], "unknown", 1), (["part"], ["unknown"], "unknown", 1), (["paid_"], ["unknown"], "unknown", 1),
                                          (["open"], ["unknown"], "unknown", 1), (["drop"], ["unknown"], "unknown", 1), (["down"], ["unknown"], "unknown", 1), (["garbage"], ["unknown"], "unknown", 1), (["stranger"], ["unknown"], "unknown", 1), (["nothing"], ["unknown"], "unknown", 1)):
            self.hold(); self.ex.fates = fates; rc, out, _ = self.run_("ok", "--tries", "1", wait=0); self.assertEqual((rc, [s for s, _ in self.rows()], self.rows(self.reg, "key, state"), len(self.calls())), (0, state, [("k#1", keys)], calls), fates); self.assertGreaterEqual(len(self.ex.events), 1, fates)
            if fates == ["back"]: self.assertNotEqual(*self.calls()); self.assertIn("l0: refunded on the chain: nothing was paid, the line may run again", out)       # another miner
            if fates == ["drop"]: self.assertIn("the miner gave up", self.rows(what="detail")[0][0])
        for extra in (("--no-explorer",), ("--dry-run",)):
            self.hold(); self.ex.fates = ["back"]; self.run_("ok", *extra, wait=0); self.assertEqual(([s for s, _ in self.rows()], self.ex.events), (["unknown"], []), extra)
    def test_a_refund_is_never_taken_for_a_payment(self):
        self.ex.fates = ["back"]; self.run_("errchannel", wait=0); self.assertEqual((self.rows(), self.rows(self.reg, "state")), ([("unknown", self.CH)], [("unknown",)])); self.assertIn("FLOP came back", self.checked("--registry", self.reg)); self.assertEqual((self.rows(), self.rows(self.reg, "state")), ([("refunded", self.CH)], []))
    def test_resolve_while_the_chain_is_asked(self):
        """`resolve` comes between the question and its answer. What the chain shows as paid is never free again; what is refunded stays as resolved."""
        f = load_tool(); f.EXPLORER = self.url
        for how, fates, state, keys in (("--retry", "paid", "settled", [("settled",)]), ("--settled", "back", "settled", [("settled",)]), ("--retry", "back", "failed", [])):
            self.hold(); self.ex.fates = [fates]; c, reg = f.db(self.db), f.registry(self.reg); (x,) = f.held(c); real = f.fate
            def late(ch): got = real(ch); self.tool("resolve", "l0", how, "--registry", self.reg); return got
            with unittest.mock.patch.object(f, "fate", late): f.ended(c, reg, x)
            self.assertEqual((self.rows()[0][0], self.rows(self.reg, "state")), (state, keys), (how, fates)); c.close(); reg.close()
    def test_the_ledger_and_the_registry_change_together(self):
        f = load_tool(); f.EXPLORER = self.url
        for fates in ("paid", "back"):
            self.hold(); self.ex.fates = [fates]; c = f.db(self.db); reg = f.registry(self.reg); (x,) = f.held(c); other = sqlite3.connect(self.reg, isolation_level=None); other.execute("BEGIN IMMEDIATE"); reg.execute("PRAGMA busy_timeout=50")
            with self.assertRaises(sqlite3.OperationalError): f.ended(c, reg, x)
            other.execute("ROLLBACK"); self.assertEqual((self.rows()[0][0], self.rows(self.reg, "state")), ("unknown", [("unknown",)]), fates); f.ended(c, reg, x); self.assertNotEqual(self.rows()[0][0], "unknown"); [y.close() for y in (c, reg, other)]
    def test_a_refund_counts_toward_the_cap_and_is_tried_once_per_run(self):
        self.hold(); self.ex.fates = ["back"]; _, out, _ = self.run_("ok", "--cap", "1", wait=0); self.assertIn("cap of 1 opened sessions reached", out); self.assertEqual(([s for s, _ in self.rows()], len(self.calls())), (["refunded"], 1))
        self.hold(); self.ex.fates = ["back", "open"]; self.run_("errchannel", wait=0); self.assertEqual(([s for s, _ in self.rows()], len(self.calls())), (["refunded", "unknown"], 2))
    def test_a_channel_that_may_be_anothers_never_moves_a_line(self):
        self.ex.kind = "ok"; self.run_("fail", wait=.5); self.assertEqual((self.rows(), self.rows(what="sure")), (self.HELD, [(None,)]))        # two channels could be ours
        for fates in (["paid"], ["back"]): self.ex.fates = fates; self.run_("ok", wait=0); self.assertEqual((self.rows(), self.ex.events), (self.HELD, []), fates); self.assertIn("l0: still HELD. It's not certain", self.tool("check", "--registry", self.reg))
        self.setUp(); self.ex.kind = "one"; self.run_("fail", wait=.5); self.assertEqual((self.rows(), self.rows(what="sure")), (self.HELD, [(1,)]))
    def test_a_run_that_was_killed_is_asked_about_too(self):
        for fates, state in ((["paid"], "settled"), (["back"], "refunded"), (["open"], "opening")):
            self.setUp(); self.ex.kind = "one"; p = self.start("sleep")
            for _ in range(200):
                if os.path.exists(self.db) and os.path.exists(self.log) and self.rows()[0][1]: break
                time.sleep(.05)
            p.kill(); p.communicate(timeout=20); subprocess.run(["pkill", "-f", self.d + "/cli"]); self.assertEqual(self.rows(), [("opening", SEEN)]); self.ex.fates = fates; self.run_("ok", wait=0, limit=20); self.assertEqual(self.rows()[0], (state, SEEN), fates)
            self.assertEqual((len(self.rows()), self.rows(self.reg, "state")), (2, [("settled",)]) if state == "refunded" else (1, [(state,)]), fates)
    def test_a_run_asks_again_while_it_goes_on(self):
        """The first line is held; while the second one is in session the chain shows how the first ended. It isn't opened again in this run."""
        for fates, state in (("paid", "settled"), ("back", "refunded")):
            self.setUp(); Path(self.jobs).write_text("".join(json.dumps({"id": f"l{i}", "key": f"k#{i}", "prompt": "Summarise: " + "text " * 100}) + "\n" for i in (0, 1)))
            Path(self.d, "cli").write_text(FAKE.replace('if mode == "ok":', 'if sum(1 for _ in open(os.environ["FAKE_LOG"])) == 1: mode = "errchannel"\nif mode == "ok":', 1)); self.ex.kind, self.ex.fates = "none", ["open", "open", "open", fates]
            rc, _, _ = self.run_("ok", wait=2.5, recheck=.3); self.assertEqual((rc, [s for s, _ in self.rows()], len(self.calls())), (0, [state, "settled"], 2), fates)
            self.assertEqual(self.rows(self.reg, "key, state"), [("k#0", "settled")] * (state == "settled") + [("k#1", "settled")], fates); self.assertIsNotNone(self.rows(what="chain_ts")[0][0])
    def test_check_says_how_each_held_line_ended(self):
        for fates, says, state in ((["paid"], "l0: PAID, but no reply was received", "settled"), (["back"], "FLOP came back. The next run tries the line again.", "refunded"), (["drop"], "still HELD. The miner gave up; claim the", "unknown"), (["open"], "still HELD. Nothing final", "unknown"), (["down"], "still HELD. The explorer gave no answer", "unknown")):
            self.hold(); self.ex.fates = fates; out = self.checked("--registry", self.reg); self.assertIn(says, out); self.assertEqual((self.rows()[0][0], self.rows(self.reg, "state")), (state, {"refunded": []}.get(state, [(state,)])), fates); self.assertEqual(len(self.calls()), 1)
        self.hold(); self.ex.fates = ["paid"]; self.assertIn("pass the --registry of its run", self.checked()); self.assertEqual(self.rows()[0][0], "unknown")
        other = os.path.join(self.d, "other.db"); self.assertIn("pass the --registry of its run", self.checked("--registry", other)); self.assertEqual((self.rows()[0][0], self.rows(other, "state"), self.ex.events), ("unknown", [], []))      # the wrong file
        self.checked("--registry", self.reg); self.assertEqual(self.checked(), "No held lines.\n")
        self.setUp(); self.ex.kind = "one"; p = self.start("ok", wait=3); time.sleep(1.5); self.ex.fates = ["back"]; err = subprocess.run([sys.executable, TOOL, "--db", self.db, "check"], capture_output=True, text=True); self.assertEqual(err.returncode, 1); self.assertIn("a run is using", err.stderr); p.communicate(timeout=20)
        gone = os.path.join(self.d, "no.db"); self.assertEqual(subprocess.run([sys.executable, TOOL, "--db", gone, "check"], capture_output=True).returncode, 1); self.assertFalse(os.path.exists(gone))
    def checked(self, *a):
        r = subprocess.run([sys.executable, "-c", EXPLORED, TOOL, self.url, "20", "--db", self.db, "check", *a], capture_output=True, text=True); self.assertEqual((r.returncode, r.stderr), (0, "")); return r.stdout
    def test_ctrl_c_during_that_question_leaves_the_line_held(self):
        self.ex.fates = ["open"]; p = self.start("errchannel", wait=0, url=self.url)
        for _ in range(200):
            if self.ex.events: break
            time.sleep(.02)
        p.send_signal(__import__("signal").SIGINT); _, err = p.communicate(timeout=20); self.assertIn("l0 is HELD until the chain shows how it ended", err); self.assertEqual(self.rows(), [("unknown", "0x" + "9" * 64)])
    FAILS = (("fail", ["failed"] * 3), ("nooffer", ["noffer"] * 2), ("fee", ["noffer"] * 2))          # what the CLI says without naming a channel, and what the run does then
    HELD = [("unknown", SEEN)]
    def test_the_explorer_changes_nothing_when_the_cli_names_the_channel_or_is_stopped(self):
        """With and without the explorer's id: the same output, states, sessions and work keys, now and in the next run."""
        for mode, limit, ch, state in (("ok", 20, "0xabc", "settled"), ("short", 20, "0xabc", "settled"), ("unknown", 20, "0x123", "unknown"), ("errchannel", 20, "0x" + "9" * 64, "unknown"), ("sleep", .8, SEEN, "unknown")):
            got = []
            for extra in ((), ("--no-explorer",)):
                self.new(); self.ex.asked.clear(); first = self.run_(mode, *extra, limit=limit); self.assertEqual(self.rows(), [(state, ch if not extra or ch != SEEN else None)], (mode, extra)); self.assertEqual(len(self.ex.asked), 0 if extra else 1)
                got.append((first, self.rows(self.reg, "key, state"), len(self.calls()), self.run_("ok", "--no-explorer", wait=0), [s for s, _ in self.rows()], len(self.calls()), self.rows(self.reg, "key, state")))
            self.assertEqual(*got, mode)
        self.assertEqual([s for s, _ in self.rows()], ["unknown"])                                          # the last one was held in the second run as well
    def test_a_failure_is_held_if_the_explorer_shows_its_channel(self):
        """The CLI names no channel, but there is one: paying again could pay twice. Found during the session, or only when asked again after it."""
        for kind, wait in (("ok", .5), ("late", .5), ("ok", 0)):
            self.new(); self.ex.asked.clear(); self.ex.kind = kind; rc, out, _ = self.run_("fail", wait=wait); at = (kind, wait); self.assertEqual((rc, self.rows()), (0, self.HELD), at); self.assertEqual(len(self.calls()), 1, at)
            self.assertIn("l0: unknown the CLI named no channel, but the explorer shows one: boom", out); self.assertEqual(self.rows(self.reg, "key, state"), [("k#1", "unknown")], at)
            self.run_("ok", wait=0); self.assertEqual((self.rows(), len(self.calls())), (self.HELD, 1), at)        # held in the next run too, until resolve
        self.assertIn(f"HELD l0: channel {SEEN}: the CLI named no channel", self.tool("status"))
    def test_an_answer_just_before_the_deadline_holds_and_a_slower_one_does_nothing(self):
        """One question has 1.6 s here (ASK), all included."""
        for kind, rows in (("slow:1.2", self.HELD), ("drip:1.2", self.HELD), ("slow:1.9", None), ("drip:2.5", None), ("trickle", None), ("headers", None)):
            self.new(); self.ex.kind = kind; t0 = time.monotonic(); rc, out, _ = self.run_("fail", "--tries", "2", wait=0); took = time.monotonic() - t0; rows = rows or [("failed", None)] * 2
            self.assertEqual((rc, self.rows(), len(self.calls()), self.rows(self.reg, "key, state")), (0, rows, len(rows), [("k#1", "unknown")] if rows == self.HELD else []), (kind, out)); self.assertLess(took, 1.9 * len(rows) + 1, kind)
            if rows == self.HELD: self.ex.kind = "ok"; self.run_("ok", wait=0); self.assertEqual((self.rows(), len(self.calls())), (rows, 1), kind)        # and it stays held
    def test_the_lookup_is_over_before_the_line_can_be_tried_again(self):
        """Whatever the question waits for, and even if one was under way when the CLI failed: its thread ends in time, and nothing is written later."""
        f = load_tool(); c = f.db(self.db); real = f.urllib.request.urlopen
        def dns(*a, **k): time.sleep(2.5); return real(*a, **k)                                              # no timeout ends a slow DNS lookup
        for kind, opener, before in (("trickle", real, 0), ("headers", real, 0), ("hangs", real, 0), ("ok", dns, 0), ("slow:1.5", real, 1), ("none", real, 1), ("trickle", real, 1), ("ok", dns, 1)):
            self.ex.kind = kind; self.ex.asked.clear(); at = (kind, before); aid = c.execute("INSERT INTO attempts(line, miner, state) VALUES('a', '5Miner0', 'opening')").lastrowid
            with unittest.mock.patch.multiple(f, EXPLORER=self.url, ASK=1, LAST_LOOK=1.5, LOOK_AT=(0,) if before else (60,)), unittest.mock.patch.object(f.urllib.request, "urlopen", opener):
                look = f.Lookup(self.db, aid, "5Miner0", ME); look.since -= 5; time.sleep(.6 if before else 0); t0 = time.monotonic(); look.end(True); took = time.monotonic() - t0
                self.assertFalse(look.t.is_alive(), at); self.assertLess(took, 1.3, at); c.execute("UPDATE attempts SET state='failed' WHERE id=?", (aid,)); time.sleep(2 if opener is dns else .6)
            self.assertEqual(c.execute("SELECT state, channel FROM attempts WHERE id=?", (aid,)).fetchone(), ("failed", None), at); c.execute("DELETE FROM attempts")
    def test_the_lookup_writes_only_to_an_open_attempt(self):
        f = load_tool(); c = f.db(self.db)
        with unittest.mock.patch.object(f, "EXPLORER", self.url): look = f.Lookup(self.db, 1, "5Miner0", ME); look.end(False); look.t.join(5); time.sleep(.2); self.assertEqual((look.t.is_alive(), self.ex.asked), (False, []))      # nothing failed: no question
        with unittest.mock.patch.object(f, "EXPLORER", self.url):
            for state, ch, want in (("opening", None, SEEN), ("opening", "0x1", "0x1"), ("failed", None, None), ("settled", None, None), ("noffer", None, None), ("unknown", None, None)):
                aid = c.execute("INSERT INTO attempts(line, miner, state, channel) VALUES('a', '5Miner0', ?, ?)", (state, ch)).lastrowid; look = f.Lookup(self.db, aid, "5Miner0", None); look.me = ME; look.since -= 1
                self.assertEqual(look.ask(time.monotonic() + 5), want == SEEN, state); self.assertEqual(c.execute("SELECT state, channel FROM attempts WHERE id=?", (aid,)).fetchone(), (state, want)); c.execute("DELETE FROM attempts")
            aid = c.execute("INSERT INTO attempts(line, miner, state) VALUES('a', '5Miner0', 'opening')").lastrowid; look = f.Lookup(self.db, aid, "5Miner0", None); look.me = ME
            with unittest.mock.patch.object(f, "within", lambda limit, g: (time.sleep(limit + .1), g())[1]), unittest.mock.patch.object(f, "channels", lambda m, until: [dict(agent=ME, miner=m, channelId=SEEN, openedAt=time.time() * 1000)]): self.assertFalse(look.ask(time.monotonic() + .2))
            self.assertEqual(c.execute("SELECT channel FROM attempts").fetchall(), [(None,)])                 # checked once more right before it writes
    def test_a_refused_open_is_not_held_and_adds_no_wait(self):
        for mode, states in self.FAILS[1:]:
            for kind, wait in (("ok", .4), ("ok", 0), ("hangs", 0), ("hangs", .4)):
                self.new(); self.ex.asked.clear(); self.ex.kind = kind; t0 = time.monotonic(); self.run_(mode, wait=wait); took = time.monotonic() - t0; at = (mode, kind, wait)
                self.assertEqual(self.rows(), [(s, None) for s in states], at); self.assertEqual(len(self.calls()), 2); self.assertEqual(self.rows(self.reg, "key, state"), []); self.assertLess(took, 2 * wait + 1.5, at)
    def test_only_a_channel_of_this_attempt_holds_a_line(self):
        """Another buyer's, an older one, another miner's, one without a time, and one that this ledger has for another attempt."""
        for mode, states in self.FAILS:
            self.new(); self.ex.kind = "none"; self.run_(mode, wait=.3); self.assertEqual(self.rows(), [(s, None) for s in states], mode); self.assertEqual(len(self.calls()), len(states))
        self.new(); self.ex.kind = "ok"; self.assertEqual(self.run_("ok", "--dry-run")[0], 0); c = sqlite3.connect(self.db)
        for i, ch in enumerate((SEEN, "0x" + "6" * 64)): c.execute("INSERT INTO attempts(line, ts, miner, state, channel) VALUES(?, 1, '5Miner0', 'settled', ?)", (f"before-{i}", ch))
        c.commit(); c.close(); self.run_("fail"); self.assertEqual(self.rows()[2:], [("failed", None)] * 3)
    def test_without_an_answer_a_failure_is_what_it_was(self):
        for mode, states in self.FAILS:
            want = None
            for kind in ("off", "none", "error", "garbage", "list", "odd", "gone", "hangs"):
                self.new(); self.ex.kind = kind; t0 = time.monotonic(); got = self.run_(mode, *(["--no-explorer"] if kind == "off" else []), wait=.2, url="http://127.0.0.1:9" if kind == "gone" else None); took = time.monotonic() - t0
                got += (self.rows(), self.rows(self.reg, "key, state"), len(self.calls())); want = want or got; self.assertEqual(got, want, (mode, kind)); self.assertEqual(self.rows(), [(s, None) for s in states])
                self.assertLess(took, 4 + 2 * len(states), (mode, kind))                                    # LAST_LOOK (2 s here) is the longest that a failure waits
    def test_a_slow_explorer_never_delays_a_session_that_did_not_fail(self):
        self.ex.kind = "hangs"; t0 = time.monotonic(); self.run_("ok", wait=.5); self.assertLess(time.monotonic() - t0, 2.4); self.assertEqual(self.rows(), [("settled", "0xabc")])
    def test_a_held_line_keeps_the_channel(self):
        p = self.start("sleep")
        for _ in range(100):
            if os.path.exists(self.db) and os.path.exists(self.log) and self.rows()[0][1]: break
            time.sleep(.05)
        p.send_signal(__import__("signal").SIGTERM); p.communicate(timeout=20); self.assertEqual(self.rows(), [("opening", SEEN)])
        url = f"https://testnet.flopscan.io/channels/{SEEN}"; self.assertIn(f"HELD l0: channel {SEEN}: run interrupted. Ask the chain with `check`, or look yourself (`flop channel ...` or {url}), then `resolve l0", self.tool("status"))
        self.assertNotIn(SEEN, self.tool("watch", "--once")); self.run_(wait=0); self.assertEqual(len(self.calls()), 1)      # held: not opened again
        self.assertIn("1 attempt(s) of l0 marked failed", self.tool("resolve", "l0", "--retry", "--registry", self.reg)); self.run_(wait=0)
        self.assertEqual(self.rows(), [("failed", SEEN), ("settled", "0xabc")])
    def test_the_explorer_is_not_asked(self):
        for extra, key in ((("--no-explorer",), None), (("--dry-run",), None), ((), "no file"), ((), "{}"), ((), "not json"), ((), '{"address": 7}'), ((), '["address"]')):
            self.new(); os.remove(self.key) if key == "no file" else key and Path(self.key).write_text(key)
            rc, out, _ = self.run_("ok", *extra); self.assertEqual((rc, self.ex.asked), (0, []), (extra, key)); self.assertEqual([s for s, _ in self.rows()], [] if "--dry-run" in extra else ["settled"])

class Speedy(http.server.BaseHTTPRequestHandler):
    """A block explorer with the history of five invented miners: 5Miner0 settles fast, 5Miner1 slowly, 5Miner2 never, 5Miner3 is new, 5Miner4 had a quiet hour."""
    def do_GET(self):
        import urllib.parse
        q = {k: v[0] for k, v in urllib.parse.parse_qs(self.path.partition("?")[2]).items()}; m, at = q["miner"], int(q.get("offset", 0)); x = self.server
        with x.lock: x.asked.append(self.path); x.now += 1; x.most = max(x.most, x.now); kind = x.kind(m) if callable(x.kind) else x.kind
        try:
            time.sleep(8 if kind == "hangs" else .02); body = {"garbage": "<html>", "list": "[1]", "odd": '{"data": [null, 7, {"miner": "' + m + '"}]}', "null": '{"data": null}'}.get(kind, json.dumps({"data": self.rows(m)[at:at + 100]}))
            self.send_response(int(kind) if kind.isdigit() else 200); self.end_headers(); self.wfile.write(body.encode())
        except OSError: pass
        finally:
            with x.lock: x.now -= 1
    @staticmethod
    def rows(m):
        if m == "5Miner0": return [ch(m, 400 + 30 * i, 40 + i) for i in range(40)]
        if m == "5Miner1": return [ch(m, 400 + 30 * i, 250 if i % 4 == 0 else 420) for i in range(40)]
        if m == "5Miner2": return [ch(m, 400 + 30 * i) for i in range(40)]
        if m == "5Miner3": return [ch(m, 400 + 30 * i, 30) for i in range(3)]
        return [ch(m, 20 + i) for i in range(98)] + [ch(m, 9000 + 60 * i, 100) for i in range(30)]
    def log_message(self, *a): pass
_n = [0]
def ch(miner, age, took=None, escrow=2, buyer=None, **k):
    """One channel as the explorer lists it: opened `age` s ago, paid after `took` s or still open. Each has a buyer of its own unless one is given."""
    _n[0] += 1; at = int((time.time() - age) * 1000)
    return dict(dict(channelId=f"0x{_n[0]:064x}", agent=buyer or f"5Buyer{_n[0]}", miner=miner, escrow=str(int(escrow * 10 ** 18)), status="open" if took is None else "settled", paymentStatus="LOCKED" if took is None else "PAID",
                     openedAt=at, updatedAt=at + int((took or 0) * 1000)), **k)

class S(unittest.TestCase):
    """--pick fast and `miners`: how fast the miners settle, from the explorer's public data."""
    @classmethod
    def setUpClass(cls):
        cls.f = load_tool(); cls.srv = http.server.HTTPServer(("127.0.0.1", 0), H); cls.ex = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Speedy); cls.ex.daemon_threads = True; cls.ex.lock = threading.Lock()
        for x in (cls.srv, cls.ex): threading.Thread(target=x.serve_forever, daemon=True).start()
        cls.ix, cls.url = (f"http://127.0.0.1:{x.server_port}" for x in (cls.srv, cls.ex))
    @classmethod
    def tearDownClass(cls):
        for x in (cls.srv, cls.ex): x.shutdown(); x.server_close()
    def setUp(self):
        self.ex.asked, self.ex.now, self.ex.most, self.ex.kind = [], 0, 0, "ok"; self.d = tempfile.mkdtemp(); self.db, self.log, self.jobs = (os.path.join(self.d, x) for x in ("l.db", "calls", "jobs.jsonl"))
        Path(self.d, "cli").write_text(FAKE); self.lines(1)
        for k, v in (("EXPLORER", self.url), ("SCORE_LIMIT", 2), ("FAST", 300)): p = unittest.mock.patch.object(self.f, k, v); p.start(); self.addCleanup(p.stop)
    def lines(self, n): Path(self.jobs).write_text("".join(json.dumps({"id": f"l{i}", "prompt": "Summarise: " + "text " * 100}) + "\n" for i in range(n)))
    CODE = EXPLORED.replace("f.main()", "f.SCORE_LIMIT = 2; f.FAST = 300; f.main()")      # these tests were written for a 300 s FAST
    def tool(self, *args, mode="ok", url=None, seed=7):
        p = subprocess.run([sys.executable, "-c", self.CODE.replace("random.seed(7)", f"random.seed({seed})"), TOOL, url or self.url, "20", "--db", self.db, *args], env=dict(os.environ, FAKE_MODE=mode, FAKE_LOG=self.log, FAKE_WAIT="0"),
                           cwd=self.d, capture_output=True, text=True, timeout=60); self.assertNotIn("Traceback", p.stderr); return p
    def run_(self, *extra, **k):
        return self.tool("run", self.jobs, "--keystore", "k.json", "--cli", f"{sys.executable} {self.d}/cli", "--indexer", self.ix, "--rpc", "http://127.0.0.1:9", "--gap", "0", "--wait", "0", "--max-waits", "0", *extra, **k)
    def calls(self): return Path(self.log).read_text().split() if os.path.exists(self.log) else []
    def sql(self, q, db=None): c = sqlite3.connect(db or self.db); r = c.execute(q).fetchall(); c.close(); return r
    def stats(self, rows): return self.f.settle_stats(rows, "5M", time.time())
    def test_fast_is_twenty_minutes(self):
        f = load_tool(); self.assertEqual(f.FAST, 1200); t = time.time()      # not pinned: the module as it ships
        rows = [ch("5M", 1500 + i, 1000) for i in range(10)] + [ch("5M", 1500, 1300), ch("5M", 600, 100)]
        s = f.settle_stats(rows, "5M", t); self.assertEqual((s["n"], s["fast"]), (11, 10))      # paid in 1,300 s: not fast; 600 s old: not counted yet
        p = subprocess.run([sys.executable, "-c", EXPLORED.replace("f.main()", "f.SCORE_LIMIT = 2; f.main()"), TOOL, self.url, "20", "--db", self.db, "miners", "--indexer", self.ix],
                           env=dict(os.environ, FAKE_MODE="ok", FAKE_LOG=self.log, FAKE_WAIT="0"), cwd=self.d, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr); self.assertIn("paid within 20 minutes", p.stdout)
    def test_the_fast_share_of_the_last_hour(self):
        ok = [ch("5M", 400 + i, 100 + i) for i in range(10)]; s = self.stats(ok); self.assertEqual((s["n"], s["fast"], s["window"], round(s["median"])), (10, 10, 3600, 104))
        for extra, n, fast in (([ch("5M", 301)], 11, 10), ([ch("5M", 290)], 10, 10), ([ch("5M", 290, 5)], 10, 10),                      # still open after 300 s: not fast; younger than 300 s: not counted yet
                               ([ch("5M", 900, 300)], 11, 11), ([ch("5M", 900, 301)], 11, 10), ([ch("5M", 900, 9, paymentStatus="REFUNDED")], 11, 10),
                               ([ch("5M", 900, escrow=.99)], 10, 10), ([ch("5M", 900, escrow=1)], 11, 10), ([ch("5M", 900, 9, buyer="5M")], 10, 10),           # too small to count; the miner's own
                               ([ch("5M", 900 + i, buyer="5Same") for i in range(5)] + [ch("5M", 950 + i, 9, buyer="5Same") for i in range(20)], 15, 10),      # the newest five of a buyer
                               ([ch("5M", 10 + i, 1, buyer="5Same") for i in range(9)] + [ch("5M", 950 + i, 9, buyer="5Same") for i in range(9)], 15, 15),     # the ones too young to count don't use them up
                               ([ok[0], dict(ok[1])], 10, 10), ([ch("5M", 900, escrow=3) | {"escrow": "x"}, ch("5M", 900) | {"escrow": None}], 10, 10)):
            s = self.stats(ok + extra); self.assertEqual((s["n"], s["fast"]), (n, fast), extra[:1])
        self.assertEqual(round(self.stats([ch("5M", 900, t) for t in (10, 20, 30, 40, 50, 60, 70, 500, 900)] + [ch("5M", 900)] * 3)["median"]), 50)          # of the paid ones, the slow ones too
    def test_a_quiet_hour_falls_back_to_a_longer_window_then_to_unknown(self):
        hour, day = [ch("5M", 400 + i, 9) for i in range(9)], [ch("5M", 7200 + i, 400) for i in range(20)]; s = self.stats(hour + day); self.assertEqual((s["n"], s["fast"]), (29, 9)); self.assertTrue(7200 <= s["window"] < 7300)
        self.assertEqual(self.stats(hour + [ch("5M", 500, 9)] + day)["n"], 10)                              # ten in the last hour are enough
        self.assertEqual(self.stats(hour + [ch("5M", 86500 + i, 9) for i in range(50)])["n"], 9)            # nothing older than a day
        v = self.f.Speed(os.path.join(self.d, "m.db")); pool = [dict(miner=f"5Miner{i}") for i in range(5)]; c = self.f.db(self.db); self.assertIsNone(v.refresh([o["miner"] for o in pool]))
        self.assertEqual([self.f.mmss(t) if (t := v.typical(o["miner"])) else None for o in pool], ["1:00", "7:00", None, None, "1:40"])        # 5Miner2 never paid, 5Miner3 has only three
        self.assertEqual((v.known["5Miner4"]["n"], v.known["5Miner3"]["n"]), (30, 3)); avg = (1 + .25 + 0 + 1) / 4; w = v.weights(c, pool)
        want = [((x + 10 * avg) / (n + 10)) ** 2 + .02 for x, n in ((40, 40), (10, 40), (0, 40), (0, 0), (30, 30))]; [self.assertAlmostEqual(a, b, 6) for a, b in zip(w, want)]          # unknown is the average
        self.assertEqual(sorted(self.ex.asked), sorted([f"/api/compute-channels?limit=100&miner=5Miner{i}" for i in range(5)] + ["/api/compute-channels?limit=100&miner=5Miner4&offset=100"]))      # a second page only where it is needed
        self.assertLessEqual(self.ex.most, 4); self.assertEqual(v.calls, 6)
    def test_weights_never_reach_zero_and_a_fast_miner_is_picked_more_often(self):
        import random
        v = self.f.Speed(os.path.join(self.d, "m.db")); t = time.time(); c = self.f.db(self.db); pool = [dict(miner=m) for m in ("5Fast", "5Slow", "5New")]
        v.known = {"5Fast": dict(checked_ts=t, n=100, fast=95, window=3600, median=60), "5Slow": dict(checked_ts=t, n=200, fast=0, window=3600, median=None)}; w = v.weights(c, pool); self.assertGreaterEqual(min(w), .02)
        rnd = random.Random(7); got = [o["miner"] for o in rnd.choices(pool, w, k=3000)]; self.assertGreater(got.count("5Fast"), 10 * got.count("5Slow")); self.assertGreater(got.count("5Slow"), 20); self.assertGreater(got.count("5Fast"), 2 * got.count("5New"))
        v.known = {"5Slow": dict(checked_ts=t, n=200, fast=0, window=3600, median=None)}; self.assertEqual(set(v.weights(c, pool)), {.02})        # all slow: still a pick among all of them
        v.known = {}; self.assertEqual(len(set(v.weights(c, pool))), 1)                                     # nothing known: equal
        v.known = {"5Fast": dict(checked_ts=t - 901, n=100, fast=95, window=3600, median=60)}; self.assertEqual(len(set(v.weights(c, pool))), 1); self.assertIsNone(v.typical("5Fast"))          # too old to use
    def test_own_sessions_count_a_little(self):
        t = int(time.time()); c = self.f.db(self.db); v = self.f.Speed(os.path.join(self.d, "m.db")); v.known = {m: dict(checked_ts=t, n=100, fast=90, window=3600, median=60) for m in ("5A", "5B")}; pool = [dict(miner=m) for m in ("5A", "5B", "5C")]
        def own(m, state, took): c.execute("INSERT INTO attempts(line, ts, miner, state, end_ts) VALUES('x', ?, ?, ?, ?)", (t - 2000, m, state, took and t - 2000 + took))
        base = v.weights(c, pool); own("5A", "noffer", 1); own("5A", "opening", None); own("5C", "settled", None); self.assertEqual(v.weights(c, pool), base)         # nothing opened, not over, no time recorded
        for _ in range(2): own("5A", "failed", 5)
        two = v.weights(c, pool); self.assertAlmostEqual(two[0], ((90 + 9) / (102 + 10)) ** 2 + .02); self.assertEqual(two[1:], base[1:])
        for _ in range(30): own("5A", "unknown", 1800)
        self.assertAlmostEqual(v.weights(c, pool)[0], ((90 + 9) / (105 + 10)) ** 2 + .02)                  # five at most
        own("5C", "settled", 300); own("5C", "settled", 301); self.assertAlmostEqual(v.weights(c, pool)[2], ((1 + 9) / (2 + 10)) ** 2 + .02)
    def test_a_run_prefers_the_fast_miner_and_random_stays_the_default(self):
        self.lines(60); picks = lambda p: re.findall(r"DRY l\d+ -> (5Miner\d)", p.stdout)
        plain = self.run_("--dry-run", "--per-miner", "99"); self.assertEqual(self.ex.asked, []); self.assertFalse(os.path.exists(os.path.join(self.d, "miners.db"))); self.assertEqual(picks(plain), picks(self.run_("--dry-run", "--per-miner", "99", "--pick", "random")))
        p = picks(self.run_("--dry-run", "--per-miner", "99", "--pick", "fast")); self.assertEqual(len(p), 60); self.assertGreater(p.count("5Miner0"), 3 * max(1, p.count("5Miner2"))); self.assertGreater(p.count("5Miner0"), picks(plain).count("5Miner0")); self.assertGreater(len(set(p)), 2)
        self.assertEqual(len(self.ex.asked), 6); self.assertEqual(self.calls(), []); self.assertEqual(self.sql("SELECT count(*) FROM attempts"), [(0,)])        # asked once for all lines; a dry run opens nothing
        self.run_("--dry-run", "--pick", "fast"); self.assertEqual(len(self.ex.asked), 6)                    # nor does the next run within 15 minutes
        c = sqlite3.connect(os.path.join(self.d, "miners.db")); c.execute("UPDATE miners SET checked_ts = checked_ts - 901 WHERE miner = '5Miner1'"); c.commit(); c.close(); self.run_("--dry-run", "--pick", "fast"); self.assertEqual(len(self.ex.asked), 7)
    def test_exclude_per_miner_and_paid_once_still_hold(self):
        self.lines(9); Path(self.d, "ex.txt").write_text("5Miner0\n5Miner3\n"); p = self.run_("--pick", "fast", "--per-miner", "2", "--exclude", os.path.join(self.d, "ex.txt"), "--min-pool", "1")
        got = self.calls(); self.assertEqual({m: got.count(m) for m in set(got)}, {"5Miner1": 2, "5Miner2": 2, "5Miner4": 2}); self.assertIn("fewer than 1 eligible offers", p.stdout)
        self.assertFalse([x for x in self.ex.asked if "5Miner0" in x or "5Miner3" in x]); self.run_("--pick", "fast", "--per-miner", "2", "--exclude", os.path.join(self.d, "ex.txt")); self.assertEqual(len(self.calls()), 6)         # paid once
        self.assertEqual(self.sql("SELECT DISTINCT state FROM attempts"), [("settled",)])
    def test_pick_fast_with_the_other_limits_and_a_shared_wallet(self):
        for kind, pick in (("ok", "fast"), ("500", "The explorer gave no settlement times (HTTP 500). Picking at random."), ("null", None)):
            self.setUp(); self.ex.kind = kind; self.lines(6); ex, lock = os.path.join(self.d, "ex.txt"), os.path.join(self.d, "wallet.lock"); Path(ex).write_text("# mine\n5Miner0\n")
            args = ("--pick", "fast", "--exclude", ex, "--wallet-lock", lock, "--max-flop", "1", "--per-miner", "9", "--max-fee-multiplier", "100")
            os.mkdir(lock); p = self.run_(*args, "--cap", "4", "--tries", "2"); self.assertIn("the wallet was still in use", p.stdout); self.assertEqual((self.ex.asked, self.calls()), ([], []))      # nothing is asked before the wallet is free
            os.rmdir(lock); p = self.run_(*args, "--cap", "4", "--tries", "2"); self.assertIn("cap of 4 opened sessions reached", p.stdout); self.assertEqual(len(self.calls()), 4, p.stdout); self.assertFalse(os.path.exists(lock))
            p = self.run_(*args, "--cap", "8", "--tries", "2", mode="fail"); self.assertIn("2 tries used, giving up", p.stdout); rows = self.sql("SELECT line, miner, state FROM attempts"); self.assertEqual([r[2] for r in rows], ["settled"] * 4 + ["failed"] * 4)
            self.assertEqual(len(set(rows)), 8); self.assertNotIn("5Miner0", self.calls()); self.assertFalse([x for x in self.ex.asked if "5Miner0" in x]); self.assertFalse(os.path.exists(lock))      # two tries, two miners
            if pick: self.assertEqual(self.sql("SELECT pick FROM run_status"), [(pick,)])
            n = len(self.ex.asked); p = self.run_("--pick", "fast", "--max-flop", "0.5", "--cap", "99", "--tries", "9"); self.assertIn("fewer than 3 eligible offers", p.stdout); self.assertEqual((len(self.calls()), len(self.ex.asked)), (8, n))          # no offer at that price: nobody to ask about
    def test_a_failing_explorer_means_a_random_pick_and_says_so(self):
        for kind, says in (("429", "HTTP 429"), ("500", "HTTP 500"), ("garbage", "an unreadable answer"), ("list", "an unreadable answer"), ("null", "an unreadable answer"), ("hangs", "no answer"), ("gone", "no answer")):
            self.setUp(); self.lines(2); self.ex.kind = kind; t0 = time.monotonic(); p = self.run_("--pick", "fast", url="http://127.0.0.1:9" if kind == "gone" else None); took = time.monotonic() - t0
            self.assertEqual((p.returncode, self.sql("SELECT line, state FROM attempts")), (0, [("l0", "settled"), ("l1", "settled")]), kind); self.assertEqual(len(self.calls()), 2); self.assertLess(took, 5, kind)          # SCORE_LIMIT, once
            self.assertIn(f"The explorer gave no settlement times ({says}). Picking at random.", p.stdout, kind); pick, = self.sql("SELECT pick FROM run_status")[0]; self.assertIn(says, pick)
            v = self.f.view(self.f.snapshot(self.db)); self.assertEqual(v["pick"], (f"The explorer gave no settlement times ({says}). Picking at random.", "amber")); self.assertLessEqual(len(self.ex.asked), 4 + 3)
            plain = self.calls(); self.setUp(); self.lines(2); self.run_(); self.assertEqual(self.calls(), plain, kind)         # the same picks as --pick random
    def test_a_scoring_error_never_stops_or_repeats_a_line(self):
        for broken in ("f.settle_stats = None", "f.Speed.weights = None", "f.Speed.refresh = None", "f.Speed.save = None", "f.Speed.typical = None", "f.Speed.__init__ = None", "f.random.choices = None"):
            self.setUp(); self.lines(2); p = subprocess.run([sys.executable, "-c", self.CODE.replace("f.main()", broken + "; f.main()"), TOOL, self.url, "20", "--db", self.db, "run", self.jobs, "--keystore", "k.json", "--cli", f"{sys.executable} {self.d}/cli", "--indexer", self.ix,
                                        "--rpc", "http://127.0.0.1:9", "--gap", "0", "--pick", "fast"], env=dict(os.environ, FAKE_MODE="ok", FAKE_LOG=self.log), cwd=self.d, capture_output=True, text=True, timeout=60)
            self.assertEqual((p.returncode, len(self.calls()), self.sql("SELECT line, state FROM attempts")), (0, 2, [("l0", "settled"), ("l1", "settled")]), (broken, p.stderr))
        for bad in ("not a database", None):                                                                # miners.db is someone else's file, or can't be written
            self.setUp(); m = os.path.join(self.d, "miners.db"); Path(m).write_text(bad) if bad else os.mkdir(m); p = self.run_("--pick", "fast"); self.assertEqual((p.returncode, len(self.calls())), (0, 1), p.stderr); self.assertGreaterEqual(len(self.ex.asked), 5)
            self.assertNotIn("at random", p.stdout); self.assertTrue(os.path.isdir(m) if not bad else Path(m).read_text() == bad)
    def test_a_locked_miners_file_costs_no_time(self):
        m = os.path.join(self.d, "m.db"); self.assertIsNone(self.f.Speed(m).refresh(["5Miner0"])); hold = sqlite3.connect(m, isolation_level=None); hold.execute("BEGIN EXCLUSIVE")
        t0 = time.monotonic(); v = self.f.Speed(m); self.assertIsNone(v.refresh(["5Miner0"])); took = time.monotonic() - t0; hold.execute("ROLLBACK"); hold.close()
        self.assertLess(took, 3); self.assertIsNotNone(v.score("5Miner0"))                                  # this run has its scores all the same
    def test_some_answers_are_enough(self):
        self.ex.kind = lambda m: "ok" if m == "5Miner0" else "500"; v = self.f.Speed(os.path.join(self.d, "m.db")); miners = [f"5Miner{i}" for i in range(5)]; self.assertIsNone(v.refresh(miners)); self.assertEqual(list(v.known), ["5Miner0"])
        w = v.weights(self.f.db(self.db), [dict(miner=m) for m in miners]); self.assertEqual(len(set(w)), 1)                        # one known miner is the average itself
        self.ex.kind = lambda m: "hangs" if m == "5Miner2" else "ok"; v = self.f.Speed(os.path.join(self.d, "m2.db")); t0 = time.monotonic(); self.assertIsNone(v.refresh(miners)); self.assertLess(time.monotonic() - t0, 3); self.assertEqual(sorted(v.known), ["5Miner0", "5Miner1", "5Miner3", "5Miner4"])
    def test_after_a_failure_the_explorer_gets_a_pause(self):
        v = self.f.Speed(os.path.join(self.d, "m.db")); self.ex.kind = "429"; self.assertEqual(v.refresh(["5Miner0", "5Miner1"]), "HTTP 429"); n = len(self.ex.asked); self.ex.kind = "ok"
        self.assertEqual(v.refresh(["5Miner0"]), "HTTP 429"); self.assertEqual(len(self.ex.asked), n); v.known["5Miner1"] = dict(checked_ts=time.time(), n=0, fast=0, window=0, median=None); self.assertIsNone(v.refresh(["5Miner0", "5Miner1"])); self.assertEqual(len(self.ex.asked), n)
        v.again = 0; self.assertIsNone(v.refresh(["5Miner0"])); self.assertEqual(len(self.ex.asked), n + 1); self.assertEqual(v.known["5Miner0"]["n"], 40)
    def test_a_failing_explorer_is_not_asked_about_everyone(self):
        many = [f"5Many{i}" for i in range(60)]
        for kind, why, most in (("429", "HTTP 429", 8), ("500", "HTTP 500", 8)): self.setUp(); self.ex.kind = kind; self.assertEqual(self.f.Speed(os.path.join(self.d, "m.db")).refresh(many), why); self.assertLessEqual(len(self.ex.asked), most)
        self.setUp(); n = []; self.ex.kind = lambda m: n.append(m) or ("429" if len(n) == 20 else "ok"); v = self.f.Speed(os.path.join(self.d, "m.db")); self.assertIsNone(v.refresh(many)); self.assertLessEqual(len(self.ex.asked), 24); self.assertGreaterEqual(len(v.known), 6)      # what it knew by then is used
    def test_miners_lists_who_is_on_offer(self):
        p = self.tool("miners", "--indexer", self.ix); self.assertEqual((p.returncode, p.stderr), (0, "")); rows = [l.split() for l in p.stdout.splitlines() if "5Miner" in l]
        self.assertEqual(rows, [["100%", "1:00", "40", "1", "h", "1", "5Miner0"], ["100%", "1:40", "30", "3", "h", "1", "5Miner4"], ["25%", "7:00", "40", "1", "h", "1", "5Miner1"], ["0%", "-", "40", "1", "h", "1", "5Miner2"], ["-", "-", "3", "-", "1", "5Miner3"]])
        for x in ("not a promise", "within 5 minutes", "5 miners", "6 questions"): self.assertIn(x, " ".join(p.stdout.split()))
        self.assertFalse(os.path.exists(self.db)); self.assertEqual(self.calls(), []); self.assertTrue(p.stdout.isascii()); self.assertIn(" 0 questions", self.tool("miners", "--indexer", self.ix).stdout)       # no ledger, no session; the second time from miners.db
        have = self.sql("SELECT * FROM miners", os.path.join(self.d, "miners.db")); self.assertEqual(len(have), 5); self.assertNotIn("5Buyer", str(have))                        # totals only
        self.assertIn("No offers", self.tool("miners", "--indexer", self.ix, "--model", "qwen/other").stdout); self.setUp(); self.ex.kind = "429"; p = self.tool("miners", "--indexer", self.ix); self.assertIn("(HTTP 429)", p.stdout); self.assertEqual(len(re.findall(r"(?m)^ +- +- .*5Miner", p.stdout)), 5)
    def test_pick_fast_needs_the_explorer(self):
        p = self.run_("--pick", "fast", "--no-explorer"); self.assertNotEqual(p.returncode, 0); self.assertIn("--pick fast needs the explorer", p.stderr); self.assertFalse(os.path.exists(self.db)); self.assertNotEqual(self.run_("--pick", "best").returncode, 0)
    def test_the_cli_may_run_for_the_whole_lifetime_of_the_channel(self):
        got = []; a = unittest.mock.Mock(cli="fake-cli", keystore="k.json", password_env=None, duration=1200)
        o = dict(miner="5M", model="qwen/qwen3-14b", escrow=1, indexer="http://ix", endpoint="http://m")
        out = json.dumps({"reply": "x", "channel": "0x" + "1" * 64, "settle_tx": "0x5"})
        with unittest.mock.patch.object(self.f, "run_cli", lambda cmd, limit, gone=None: got.append(limit) or (0, out, "")):
            self.assertEqual(self.f.run_session(a, o, "p", 10)["state"], "settled"); a.duration = 3600; self.f.run_session(a, o, "p", 10)
        self.assertEqual(got, [4200, 11400])      # the lifetime at 3 s a block, and 10 minutes; not --duration + 600
    def test_the_typical_time_in_the_view(self):
        self.lines(1); Path(self.d, "ex.txt").write_text("5Miner1\n5Miner2\n5Miner3\n5Miner4\n"); p = self.run_("--pick", "fast", "--exclude", os.path.join(self.d, "ex.txt"), "--min-pool", "1"); self.assertEqual(self.sql("SELECT typical, pick FROM run_status"), [(60, "fast")], p.stdout)
        st = dict(phase="in_session", pid=os.getpid(), started_ts=1, updated_ts=9, line="a", miner="5MinerAb", tries=3, cap=9, duration=1200, max_fee=50, lines='[{"id": "a"}]', typical=250, pick="fast"); snap = lambda **k: dict(V.snap(self, [dict(line="a", state="opening", ts=100, end_ts=None, miner="5MinerAb")], dict(st, **k), live="LIVE"), now=232)
        v = self.f.view(snap()); self.assertEqual((v["typical"], v["pick"]), ("4:10", ("Fast miners are picked more often, by their public history. It is not a promise.", "grey"))); bare = self.f.view(snap(typical=None, pick=None)); self.assertEqual((bare["typical"], bare["pick"]), (None, None))
        self.assertEqual({k: x for k, x in v.items() if k not in ("typical", "pick")}, {k: x for k, x in bare.items() if k not in ("typical", "pick")}); text = lambda v, w: ["".join(t for t, _ in ps) for ps in self.f.screen(v, w)]
        for w in (40, 60, 80, 101, 102, 112, 118, 119, 126, 127, 132):
            d = next(l for l in text(v, w) if "└ " in l); self.assertEqual("LIMIT 2:12 / 70:00   typical 4:10   EXPLORER –  " in d, w >= 102, (w, d)); self.assertEqual("ESCROW CAP" in d, w >= 119, (w, d)); self.assertIn("LIMIT 2:12 / 70:00", d); self.assertEqual("TIME USED: ■" in d, w >= 60); self.assertNotIn("typical", "".join(text(bare, w)))
        info = "\n".join(text(v, 112)); self.assertIn("• Fast miners are picked more often, by their public history. It is not a promise.\n", info); self.assertEqual(info.count("typical"), 1)
        for k in (dict(phase="between"), dict(phase="waiting_fee")): self.assertIsNone(self.f.view(snap(**k))["typical"])
    def test_an_older_ledger_gets_the_new_status_columns(self):
        c = self.f.db(self.db); [c.execute(f"ALTER TABLE run_status DROP COLUMN {k}") for k in ("pick", "typical")]; c.close(); self.assertIsNone(self.f.view(self.f.snapshot(self.db))["pick"]); self.run_("--pick", "fast"); self.assertEqual(self.sql("SELECT pick, phase FROM run_status"), [("fast", "stopped")])

class V(unittest.TestCase):
    """The view model and helpers, in process."""
    @classmethod
    def setUpClass(cls): cls.f = load_tool()
    def snap(self, attempts=(), status=None, live="DONE"):
        base = dict(id=0, line="x", ts=100, miner="5MinerAbcdefgh", model="qwen/qwen3-14b", escrow=1.0, state="settled", detail="settled",
                    end_ts=160, completion_tokens=500, finish_reason="stop", cooperative=1, verified_turns=1, planned_gn=9, reply_note=None)
        return dict(db="l.db", now=200, attempts=[dict(base, id=i, **a) for i, a in enumerate(attempts)], status=status, live=live)
    def test_scrub(self):
        s = self.f.scrub("open '/Users/someone/wallet.json' failed; env FLOP_PW unset; see https://x.example/a/b; k.json\x1b[2J")
        for bad in ("/Users", "someone", "FLOP_PW", "k.json", "\x1b"): self.assertNotIn(bad, s)
        self.assertIn("https://x.example/a/b", s)
        self.assertEqual(self.f.scrub("keystore password environment variable is unset: my_pw"), "keystore password environment variable is unset: <env>")
        for p in ("./wallet.json", "../keys/k.json", "keys/wallet.json", "~/k"): self.assertEqual(self.f.scrub(f"open '{p}'"), "open '<path>'")
        for keep in ("SESSION_FAILED: direct session open refused: chain fee multiplier 84.5", "--password-env is required with --keystore"):
            self.assertEqual(self.f.scrub(keep), keep)
    def test_safe_out_never_raises_for_the_view(self):
        class Broken:
            def write(self, s): raise OSError("view gone")
            def flush(self): raise OSError("view gone")
        real = io.StringIO(); o = self.f.SafeOut(Broken(), real); o.write("12:00:00 l0 -> 5Miner0 qwen escrow 1 FLOP\n"); o.flush(); o.write("next\n")
        self.assertEqual(real.getvalue(), "12:00:00 l0 -> 5Miner0 qwen escrow 1 FLOP\nnext\n")
    def test_liveness(self):
        L = self.f.liveness; me = os.getpid(); t = int(time.time())
        self.assertIsNone(L(None)); self.assertEqual(L(dict(phase="stopped", pid=me, started_ts=t)), "DONE")
        self.assertEqual(L(dict(phase="in_session", pid=0, started_ts=t)), "STALE"); self.assertEqual(L(dict(phase="in_session", pid=-1, started_ts=t)), "STALE")
        self.assertEqual(L(dict(phase="in_session", pid=me, started_ts=t)), "LIVE")
        self.assertEqual(L(dict(phase="in_session", pid=me, started_ts=t - 3600)), "STALE")    # this pid started after that run: recycled
        dead = subprocess.Popen(["true"]); dead.wait(); self.assertEqual(L(dict(phase="in_session", pid=dead.pid, started_ts=t)), "STALE")
    def test_view_words_and_labels(self):
        st = dict(phase="stopped", stop_reason="cap of 2 opened sessions reached", cap=2, tries=3, model="qwen/qwen3-14b", fee=1.25, max_fee=50,
                  pool=4, duration=1200, updated_ts=190, lines=json.dumps([{"id": "a", "guard": None}, {"id": "b", "guard": None},
                                                                        {"id": "c", "guard": "too big"}, {"id": "d", "guard": None}]))
        v = self.f.view(self.snap([dict(line="a"), dict(line="b", state="failed", detail="boom", end_ts=120),
                                   dict(line="b", state="settled", reply_note="reply too short (10 chars)", ts=130, end_ts=150)], st))
        rows = {r["line"]: r for r in v["rows"]}
        self.assertEqual([rows[k]["state"] for k in "abcd"], ["settled", "settled", "skipped", "not run"])
        v2 = self.f.view(self.snap([dict(line="d", state="noffer", detail="no live signed offer")], st))
        self.assertEqual({r["line"]: r["state"] for r in v2["rows"]}["d"], "refused"); self.assertIn(("1 refused", "refused"), v2["counts"])
        self.assertEqual(rows["b"]["note"], "reply NOT accepted: reply too short (10 chars); 1 earlier try failed"); self.assertEqual(rows["b"]["try_"], "2/3")
        self.assertEqual(rows["a"]["miner"], "5MinerAb"); self.assertEqual(rows["a"]["took"], "1:00")
        self.assertEqual(v["metrics"], [("SETTLED MAX", "2.0 FLOP", "", False), ("CAP", "3/2", "opened", False), ("POOL", "4", "eligible", False), ("FEE", "1.2x", "", False)])
        self.assertIn(([("DONE: cap of 2 opened sessions reached (%s)" % self.f.clock(190), "b")], False), v["info"])
        text = "\n".join(self.f.plain(v, 100)); self.assertTrue(text.isascii())
        self.assertIn("one session at a time, not parallel lanes", text); self.assertNotIn("5MinerAbc", text)
    def test_screen_fits_the_terminal_and_keeps_what_matters(self):
        st = dict(phase="waiting_fee", pid=os.getpid(), started_ts=1, line="job-7", cap=20, tries=3, model="qwen/qwen3-14b", fee=100.0, max_fee=50, updated_ts=190,
                  note="fee multiplier 100.0x > 50x; waiting 120 s", lines=json.dumps([{"id": f"job-{i}", "guard": None} for i in range(30)]))
        atts = [dict(line=f"job-{i}", ts=100 + i) for i in range(6)] + [dict(line="job-6", state="unknown", detail="killed")]
        for mode, live in (("live", "LIVE"), ("watch", "STALE")):
            v = self.f.view(self.snap(atts, st, live=live), mode)
            for w in (60, 80, 100, 112, 200):
                for h in (16, 23, 30, 40, 60):
                    s = self.f.screen(v, w, h); text = "\n".join("".join(t for t, _ in ps) for ps in s)
                    self.assertLessEqual(len(s), h, (mode, w, h)); self.assertLessEqual(max(sum(len(t) for t, _ in ps) for ps in s), w)
                    for must in ("PAID RUN" if mode == "live" else "READ-ONLY: SPENDS NOTHING", "job-6", "HELD", "fee multiplier 100.0x > 50x" if live == "LIVE" else "STALE: the run"):
                        self.assertIn(must, text, (mode, w, h))
        self.assertEqual(self.f.view(self.snap([], dict(st, dry_run=1), live="LIVE"), "live")["badge"][0], "DRY RUN: SPENDS NOTHING")
    STATES = {"starting": ("starting", None, "STARTING"), "offers": ("reading_offers", "reading signed offers", "BETWEEN SESSIONS"),
              "wallet": ("waiting_wallet", "another program is using this wallet; starts when it finishes (1:24)", "WAITING"),
              "pool": ("waiting_pool", "2 eligible offers (< 3); waiting 120 s", "WAITING"), "fee": ("waiting_fee", "fee multiplier 60.0x > 50x; waiting 120 s", "WAITING"),
              "session": ("in_session", "opened on 5MinerAb", "IN SESSION"), "between": ("between", "settled: settled", "BETWEEN SESSIONS"),
              "dry": ("between", "dry run: would open on 5MinerAb, escrow 0.9", "DRY RUN"), "capped": ("stopped", None, "DONE"), "finished": ("stopped", None, "DONE"),
              "stale": ("in_session", "x", "STALE"), "none": (None, None, "NO RUN STATUS")}
    def state(self, name, mode="live", lines=8, used=132):
        """view() of one ledger in one state: line-1 is the current line, `used` seconds into the CLI's 70:00 when it is in session; the others are
        settled, held, failed, refused, skipped, queued."""
        phase, text, _ = self.STATES[name]; ids = [f"line-{i}" for i in range(1, lines + 1)]
        st = dict(phase=phase, note=text, pid=os.getpid(), started_ts=1, updated_ts=9000, line="line-1", miner="5MinerAb", escrow=0.9, cap=20, tries=3, pool=70,
                  fee=12.3, max_fee=50, duration=1200, dry_run=int(name == "dry"), stop_reason={"capped": "cap of 4 opened sessions reached"}.get(name, "end of the job file"),
                  model="qwen/qwen3-14b", lines=json.dumps([{"id": l, "guard": "too big" if l == "line-7" else None} for l in ids]))
        atts = [dict(line="line-2", ts=8000, end_ts=8048, completion_tokens=1208), dict(line="line-3", state="unknown", detail="CLI killed", ts=8100, end_ts=8200),
                dict(line="line-4", state="failed", detail="boom", miner="5MinerFail", ts=8300, end_ts=8310),
                dict(line="line-5", state="noffer", detail="SESSION_FAILED: no live signed offer", miner="5MinerGone", ts=8400, end_ts=8401)]
        if name in ("session", "stale"): atts.append(dict(line="line-1", state="opening", escrow=0.9, ts=9000, end_ts=None, completion_tokens=None))
        if name in ("between", "finished"): atts.append(dict(line="line-1", escrow=0.9, ts=9000, end_ts=9100))
        live = {"capped": "DONE", "finished": "DONE", "stale": "STALE", "none": None}.get(name, "LIVE")
        snap = self.snap([] if name in ("starting", "dry") else atts, None if name == "none" else st, live=live)
        return self.f.view(dict(snap, now=9000 + used), mode)
    def session(self, used=132, mode="live", lines=8): return self.state("session", mode, lines, used)
    def text(self, v, w=112, h=None): return ["".join(t for t, _ in ps) for ps in self.f.screen(v, w, h)]
    LIVE = ("starting", "offers", "wallet", "pool", "fee", "session", "between", "dry")
    def sections(self, s):
        """The rows under each section's rule, without the blank ones."""
        out = {}; at = None
        for l in s:
            if l.startswith("── ") or l.startswith("-- "): at = l[3:].split("  ")[0].split(" ─")[0].split(" --")[0]; out[at] = []
            elif set(l.strip()) & set("─-") and not set(l.strip()) - set("─-"): at = None
            elif at and l.strip(): out[at].append(l)
        return out
    def table(self, s): i = next(i for i, l in enumerate(s) if l[:1] in "╭"); return s[i:next(j for j, l in enumerate(s) if l[:1] == "╰") + 1]
    def test_every_state_shows_every_field_of_the_view(self):
        for name, (_, _, title) in self.STATES.items():
            for mode, badge in (("live", "PAID RUN"), ("watch", "READ-ONLY: SPENDS NOTHING")):
                v = self.state(name, mode); s = self.text(v); out = "\n".join(s); squeezed = " ".join(out.split()); at = (name, mode); self.assertEqual(self.f.doing(v), title)
                self.assertIn("DRY RUN: SPENDS NOTHING" if name == "dry" else badge, s[0]); self.assertEqual("SPENDS NOTHING" in out, mode == "watch" or name == "dry"); self.assertTrue(s[0].endswith("◷ " + v["clock"]))
                figures = " ".join(" ".join(s[3:5]).split()); self.assertEqual(s[3].split(), "SETTLED MAX CAP POOL FEE MODEL DB".split())
                for x in [f"{val} {unit}".strip() for _, val, unit, _ in v["metrics"]] + [v["model"], v["db"]]: self.assertIn(x, figures, at)
                want = [self.f.shown(", ".join(t for t, _ in v["counts"])), " ".join(v["key"] or ())] + [x for m, d in v["miners"] for x in (m, d)]
                want += [w for _, _, t in v["log"] for w in re.split(r"[:,] ", t, maxsplit=0 if ": " in t else 1)]          # the same words, with the designer's signs
                for r in v["rows"]: want += [f"{r['line']} {self.f.mark(r['state'])[0]} {self.f.shown(r['state'])} {r['try_']} {r['miner']} {r['max']}", r["took"], re.sub(r"^(\d)(\d{3})$", r"\1,\2", r["tokens"]), r["note"][:30]]
                for x in want: self.assertIn(" ".join(x.split()), squeezed, at)
                self.assertEqual(sum(x in squeezed for x in (v["progress"], v["progress"].replace("runnable ", ""))), 1, at)
                self.assertEqual(v["key"] is None, mode == "live" and title in ("DONE", "STALE", "NO RUN STATUS"))
    def test_status_says_what_is_true_now_and_info_what_the_figures_mean(self):
        says = {"starting": "starting", "offers": "between sessions: reading signed offers", "session": "line-1 in session on 5MinerAb: 2:12 of 70:00", "between": "between sessions: last session settled",
                "dry": "dry run: would open on 5MinerAb, escrow 0.9", "capped": "DONE: cap of 4 opened sessions reached ", "finished": "DONE: end of the job file ", "stale": "STALE: the run (pid ", "none": "no run status in this ledger"}
        for name, (_, _, title) in self.STATES.items():
            for mode in ("live", "watch"):
                v = self.state(name, mode); s = self.text(v); sec = self.sections(s); out = "\n".join(s); at = (name, mode); status, info = sec["STATUS"], sec["INFO"]
                self.assertEqual(list(sec), ["STATUS", "RECENT MINERS", "LOG", "INFO"]); self.assertIn("── STATUS  this run ─", out); self.assertTrue(status[0].startswith("● "), at)
                alive = name in self.LIVE; self.assertEqual((status[0].startswith("● LIVE  pid ok"), out.count("LIVE"), out.count("pid ok")), (alive, int(alive), int(alive)), at)
                if name in says: self.assertEqual(sum(says[name] in l for l in status), 1, at); self.assertEqual(out.count(says[name]), 1, at)
                if name in ("wallet", "pool", "fee"): self.assertEqual(out.count(self.STATES[name][1].split(" (1:24)")[0]), 1, at); self.assertFalse(any("waiting 120 s" in l for l in status), at)     # the table says it
                self.assertEqual(any(l.startswith("• last event ") for l in status), name != "capped", at); self.assertTrue(all(re.match(r"[●•] ", l) for l in status), at)
                want = ["• " + x for x in v["insights"]] + ["• SETTLED MAX adds the offer minimums. It is not the bill.", "• CAP counts failed and held lines. A refusal does not."]
                if alive and name != "dry": want += ["• FEE waits while the multiplier is above 50x.", "• One step: open, serve, settle. No progress shows until the CLI exits.", "• Stopping a session leaves that line HELD until the chain shows how it ended."]
                self.assertEqual(info, want, at); self.assertEqual(len(re.findall("(?i)no progress (?:shows )?until the CLI exits", out)), int(alive and name != "dry"), at); self.assertEqual(out.count("resolve"), int(alive and name not in ("dry", "starting")), at)
        done = self.f.view(self.snap([dict(line="a")], dict(phase="stopped", stop_reason="end of the job file", cap=2, tries=3, updated_ts=190)))
        self.assertEqual("\n".join(self.text(done)).count(self.f.clock(190)), 1)                       # DONE has the time of the last event
        for w, h in ((112, 30), (79, 39), (79, 23)):                                                  # without INFO the sentence says it, if it fits whole
            s = "\n".join(self.text(self.session(), w, h)); self.assertNotIn("── INFO", s); self.assertEqual(s.count("no progress until the CLI exits"), 1)
        for w, sep in ((132, r"  ·  "), (112, r"\n• ")):
            self.assertRegex("\n".join(self.text(self.state("capped"), w)), rf"(?m)^• HELD: line-3: a new run asks the chain how these lines ended{sep}up to 1.0 FLOP at risk: check the wallet's channels$")
    def ledger(self, *sessions, **st):
        """view() of a run with the lines l1 to l9 and these sessions: (line, state, minutes or None for no end time, detail). `st` changes run_status, or `live`."""
        at, atts = 10000, []
        for line, state, took, *detail in sessions:
            atts.append(dict(line=line, state=state, ts=at, end_ts=None if took is None else at + round(took * 60), detail=detail[0] if detail else state)); at += 5000       # long waits in between
        rs = dict(dict(phase="reading_offers", note="reading signed offers", pid=os.getpid(), started_ts=1, updated_ts=at, line="l9", cap=99, tries=3, model="m", lines=json.dumps([{"id": f"l{i}", "guard": None} for i in range(1, 10)])), **st)
        live = rs.pop("live", "LIVE"); return self.f.view(dict(self.snap(atts, rs, live=live), now=at))
    def says(self, what, *sessions, **st): return [x for x in self.ledger(*sessions, **st)["insights"] if what in x]
    def test_info_names_the_cause_that_comes_back(self):
        late, boom = "miner acknowledgement timed out", "boom at /Users/someone/wallet.json"; fails = lambda *ds: [("l1", "failed", 1, d) for d in ds]; says = lambda *ds, **k: self.says("failures", *fails(*ds), **k)
        for ds, want in (((), []), ((late,), []), ((late, boom), []), ((boom, boom, boom), []), ((late, "RPC unreachable"), []), ((late, late), ["2 of 2 failures: miner timed out."]),
                         ((late, boom, "turn 2 timed out after 90000ms", late), ["3 of 4 failures: miner timed out."]), ((late, late, "RPC unreachable", "RPC unreachable: timed out"), ["2 of 4 failures: chain node not reachable."])):      # a tie: the later one
            self.assertEqual(says(*ds), want, ds); self.assertEqual(says(*ds, live="DONE"), want); self.assertEqual(says(*ds, dry_run=1), want)
        self.assertEqual(self.says("failures", ("l1", "failed", 1, late), ("l2", "unknown", 1, late), ("l3", "noffer", 1, late), ("l4", "noffer", 1, late)), [])            # held is not failed, and neither is refused
        for detail, want in (("invalid Polkadot keystore or incorrect password", "wallet password not accepted"), ("keystore password environment variable is unset: X", "wallet password not accepted"), ("Insufficient asset or fee balance", "wallet balance too low"),
                             ("insufficient free balance: 0 FLOP; live minimum is 1 FLOP", "wallet balance too low"), ("RPC unreachable: connection to wss://x.example timed out after 9 s", "chain node not reachable"), ("CLI still running after 1800 s (stopped): check", "time limit reached"),
                             ("session inference deadline exceeded", "miner timed out"), ("computeChannel.MinerCapacityFullyReserved: D-1", "miner had no room"), ("fetch failed", "connection failed"), ("The operation was aborted due to timeout", "timed out"), ("boom", None), ("", None), (None, None)):
            self.assertEqual(self.f.cause(detail), want, detail)
    def test_info_says_how_long_settled_sessions_took(self):
        paid = lambda *ts: [(f"l{i}", "settled", t) for i, t in enumerate(ts, 1)]
        for ts, want in (((), []), ((4,), []), ((4, 11), []), ((4, 11, 3), ["Settled in 4 min typical, 11 min slowest (3 sessions)."]), ((4, 11, 3, .5), ["Settled in 4 min typical, 11 min slowest (4 sessions)."]), ((.5, .75, .8), ["Settled in 45 s typical, 48 s slowest (3 sessions)."]),
                         ((4, 11, None), []), ((4, 11, 3, None), ["Settled in 4 min typical, 11 min slowest (3 sessions)."])): self.assertEqual(self.says("Settled in", *paid(*ts)), want, ts); self.assertEqual(self.says("Settled in", *paid(*ts), live="DONE"), want, ts)
        self.assertEqual(self.says("Settled in", *paid(4, 11), ("l3", "settled", 30, "CLI still running after 1800 s (stopped)"), ("l4", "failed", 1), ("l5", "unknown", 1)), [])      # settled by hand: the time is the time limit
        self.assertEqual([self.f.span(s) for s in (0, 1, 59, 59.5, 89, 90, 3600, 5399, 5400, 9000)], ["1 s", "1 s", "59 s", "1 min", "1 min", "2 min", "60 min", "90 min", "1.5 h", "2.5 h"])
    def test_info_says_how_much_time_is_left(self):
        paid = [(f"l{i}", "settled", 4) for i in (1, 2, 3)]; left = lambda *xs, **st: self.says(" left for ", *xs, **st)
        for n in (0, 1, 2): self.assertEqual(left(*paid[:n], line="l4"), [])
        self.assertEqual(left(*paid, line="l4"), ["About 25 min left for 6 lines, at the pace of the last 3."])                      # 24; the 80 minutes between the sessions are waits
        self.assertEqual(left(*paid, line="l3", phase="between"), left(*paid, line="l4")); self.assertEqual(left(*paid, line="l9"), ["About 4 min left for 1 line, at the pace of the last 3."])
        self.assertEqual(left(*paid, ("l4", "opening", None), line="l4", phase="in_session"), left(*paid, line="l4"))                 # the one in session is not over
        self.assertEqual(left(*paid, ("l4", "failed", 1), ("l4", "failed", 1), ("l4", "opening", None), line="l4", phase="in_session"), left(*paid, line="l4"))             # nor on its last try
        slow = [("l1", "failed", 20), ("l1", "noffer", 1), *paid[:2], ("l3", "failed", 5), ("l3", "failed", 5), ("l3", "failed", 5)]; self.assertEqual(left(*slow, line="l9"), ["About 15 min left for 1 line, at the pace of the last 3."])        # 44 / 3: failed tries and refused opens take time too
        self.assertEqual(left(*paid[:2], ("l3", "failed", 5), line="l9"), []); self.assertEqual(left(*paid[:2], ("l3", "unknown", 4), line="l9"), ["About 4 min left for 1 line, at the pace of the last 3."])      # failed once is not over; held is
        self.assertEqual(left(*[(f"old{i}", "settled", 60) for i in range(5)], *[(f"new{i}", "settled", 2) for i in range(10)], line="l8"), ["About 4 min left for 2 lines, at the pace of the last 10."])
        self.assertEqual(left(*paid, line="l1", lines=json.dumps([{"id": "l1"}, {"id": "big", "guard": "too big"}, {"id": "l7"}])), ["About 4 min left for 1 line, at the pace of the last 3."])
        for cap, want in ((9, "25 min left for 6 lines"), (5, "8 min left for 2 of 6 lines (CAP)"), (4, "4 min left for 1 of 6 lines (CAP)"), (None, "25 min left for 6 lines")): self.assertEqual(left(*paid, line="l4", cap=cap), [f"About {want}, at the pace of the last 3."])
        self.assertEqual(left(*paid, line="l4", cap=3), []); self.assertEqual(left(*paid, ("l4", "opening", None), line="l4", phase="in_session", cap=4), ["About 4 min left for 1 of 6 lines (CAP), at the pace of the last 3."])
        for st in (dict(live="DONE"), dict(live="STALE"), dict(live=None), dict(dry_run=1), dict(line="l3", lines='[{"id": "l1"}, {"id": "l3"}]')): self.assertEqual(left(*paid, **dict(dict(line="l4"), **st)), [], st)       # over, a dry run, nothing left
        self.assertEqual(left(*[(f"l{i}", "settled", 50) for i in (1, 2, 3)], line="l4"), ["About 5 h left for 6 lines, at the pace of the last 3."]); self.assertEqual(left(*[(f"l{i}", "settled", .01) for i in (1, 2, 3)], line="l9"), ["About 1 min left for 1 line, at the pace of the last 3."])
        self.assertEqual(left(*[(f"l{i}", "settled", None) for i in (1, 2, 3)], line="l4"), [])                                       # a ledger without end times
    def test_the_insights_come_first_in_info_and_go_last(self):
        xs = [(f"l{i}", "settled", 4) for i in (1, 2, 3)] + [("l4", "failed", 1, "miner acknowledgement timed out")] * 2; v = self.ledger(*xs, line="l4", max_fee=50)
        want = ["• 2 of 2 failures: miner timed out.", "• Settled in 4 min typical, 4 min slowest (3 sessions).", "• About 25 min left for 6 lines, at the pace of the last 3."]; info = lambda s: self.sections(s).get("INFO", [])
        self.assertEqual(info(self.text(v))[:4], want + ["• SETTLED MAX adds the offer minimums. It is not the bill."]); self.assertEqual(len(info(self.text(v))), 8); seen = [len(info(self.text(v, 112, h))) for h in range(60, 15, -1)]
        self.assertEqual(sorted(set(seen)), [0, 3, 8]); self.assertEqual(seen, sorted(seen, reverse=True)); old = self.ledger(*[(l, s, None, *d) for l, s, _, *d in xs[:3]]); self.assertEqual(old["insights"], [])       # a short terminal drops the fixed notes first
        for h in range(16, 60): self.assertTrue({len(self.text(x, 112, h)) <= h for x in (v, old)} == {True}); self.assertNotIn("INFO", " ".join(self.text(old, 112, h)) if len(info(self.text(old, 112, h))) == 0 else "")
        for h in (*range(16, 62), None): self.assertEqual(len(re.findall("(?i)no progress (?:shows )?until the CLI exits", "\n".join(self.text(self.long_run(4, 8), 112, h)))), 1, h)        # said in STATUS when the notes are gone
    def test_what_the_chain_said_is_in_the_note_and_the_log(self):
        v = self.ledger(("l1", "settled", 4), ("l2", "settled", 4, self.f.NO_REPLY), ("l3", "unknown", 3, self.f.GAVE_UP), ("l4", "unknown", 30, "CLI still running"), ("l5", "settled", 30, "CLI still running"), line="l6", max_fee=50)
        notes = {r["line"]: (r["state"], r["note"]) for r in v["rows"]}; self.assertEqual([notes[f"l{i}"] for i in range(1, 6)], [("settled", "reply accepted"), ("paid", "paid, but no reply received"), ("HELD", "miner gave up; claim the escrow back"), ("HELD", "unknown: CLI still running: check the wallet's channels, then resolve"), ("paid", "paid, but no reply received")])
        s = "\n".join(self.text(v)); self.assertIn(" miner gave up; claim the escrow back ", s); self.assertIn(" paid, but no reply received ", s); self.assertRegex(s, r"l3  held +the miner gave up before any work"); self.assertRegex(s, r"l5  paid +no reply received, 500 tokens")
    def test_what_became_of_held_lines_is_on_the_screen(self):
        v = self.ledger(("l1", "settled", 4), ("l2", "settled", 4, self.f.NO_REPLY), ("l3", "refunded", 3, self.f.REFUNDED), ("l4", "unknown", 3, self.f.GAVE_UP), line="l6", max_fee=50); s = "\n".join(self.text(v)); by = {r["line"]: r for r in v["rows"]}
        self.assertEqual([by[f"l{i}"]["state"] for i in range(1, 5)], ["settled", "paid", "refunded", "HELD"]); self.assertEqual((by["l3"]["try_"], by["l4"]["try_"]), ("0/3", "1/3")); self.assertIn(" escrow is back; a new run tries again ", s)
        self.assertEqual([c for c, _ in v["counts"]][:2], ["1 settled", "1 paid"]); self.assertIn("1 refunded", dict(v["counts"])); self.assertRegex(s, r"l3  refunded +the escrow came back"); self.assertEqual((self.f.mark("paid"), self.f.mark("refunded")), (("■", "cyan"), ("□", "tile")))
    def test_status_lists_the_refunds(self):
        """What the wallet can still claim, and what came back, until the line opens a new session. Nothing is said when there is nothing."""
        of = lambda xs, w=112, h=None, **k: [l for l in self.sections(self.text(self.ledger(*xs, line="l6", max_fee=50, **k), w, h)).get("STATUS", []) if "REFUNDS" in l]; G, R = self.f.GAVE_UP, self.f.REFUNDED
        gone, back, held = ("l1", "unknown", 3, G), ("l2", "refunded", 3, R), ("l3", "unknown", 30, "CLI still running"); one = float(self.ledger(gone)["rows"][0]["max"]); n = lambda k: f"{k * one:.1f} FLOP"
        self.assertEqual(of([gone, back, held]), [f"• REFUNDS: {n(1)} to claim (1 line)  ·  {n(1)} came back (1 session)"])
        self.assertEqual(of([gone, ("l4", *gone[1:])]), [f"• REFUNDS: {n(2)} to claim (2 lines)"]); self.assertEqual(of([back, back, ("l2", "failed", 1, "boom")]), [f"• REFUNDS: {n(2)} came back (2 sessions)"])
        for st in ("settled", "opening", "unknown"): self.assertEqual(of([back, ("l2", st, 4)]), [], st)                   # it is in use again
        self.assertEqual(of([held, ("l4", "settled", 4), ("l5", "failed", 1, "refunded")]), [])            # a line that is only held may still be paid
        for k in (dict(), dict(phase="stopped", stop_reason="end of the job file", live="DONE")):           # a short terminal gives up what came back, then the rest; HELD stays
            seen = [of([gone, back], 112, h, **k) for h in range(60, 15, -1)]; sizes = [len(x[0]) if x else 0 for x in seen]; self.assertEqual(sizes, sorted(sizes, reverse=True)); self.assertEqual(len(set(sizes)), 3)
            for h in range(16, 61): t = self.text(self.ledger(gone, back, line="l6", max_fee=50, **k), 112, h); self.assertLessEqual(len(t), h); self.assertIn("HELD: ", "\n".join(t))
            for w in range(40, 133): self.assertTrue(all(len(l) <= w for l in self.text(self.ledger(gone, back, line="l6", max_fee=50, **k), w)))
    def test_status_is_one_line_if_it_fits(self):
        ended = lambda w, **k: self.sections(self.text(self.f.view(self.snap([], dict(dict(phase="stopped", stop_reason="interrupted (Ctrl-C)", cap=2, tries=3, updated_ts=190, lines='[{"id": "a"}]'), **k))), w))["STATUS"]; t = self.f.clock(190)
        self.assertEqual(ended(112), [f"● DONE: interrupted (Ctrl-C) {t}  ·  0 of 1 lines finished  ·  1 queued"]); self.assertEqual(ended(60), [f"● DONE: interrupted (Ctrl-C) ({t})", "• 0 of 1 runnable lines finished  ·  1 queued"])
        n = len(ended(112)[0]); self.assertEqual((len(ended(80)), n), (1, 76)); self.assertEqual((len(ended(n)), len(ended(n - 1))), (1, 2))
        self.assertEqual(self.sections(self.text(self.long_run(4, 8)))["STATUS"], ["● LIVE  pid ok  ·  3 of 8 lines finished  ·  3 settled, 1 in session, 4 queued", f"• last event {self.f.clock(9000)}", "• job-4 in session on 5MinerAb: 2:12 of 70:00"])
        held = self.sections(self.text(self.ledger(("l1", "unknown", 1), phase="stopped", stop_reason="end of the job file", live="DONE")))["STATUS"]; self.assertEqual((len(held), held[1][:13], held[0][-8:]), (3, "• HELD: l1: a", "8 queued"))
        for name in self.STATES: self.assertEqual(sum("lines finished" in l for l in self.text(self.state(name), 200)), 1, name)
        for lines in (2, 3, 12, 60, 101):                                   # the same number of rows from the first line to the last, at every width
            vs = [f(at, lines) for at in sorted({1, 2, 3, 9, 10, 11, lines // 2, lines - 1, lines}) if 1 <= at <= lines for f in (self.before, self.long_run)]
            for w in range(40, 133): self.assertEqual(len({len(self.sections(self.text(v, w))["STATUS"]) for v in vs}), 1, (lines, w))
    def before(self, at, lines):
        """long_run() just before the session with line `at` opens."""
        ids = [f"job-{i}" for i in range(1, lines + 1)]; st = dict(phase="reading_offers", note="reading signed offers", pid=os.getpid(), started_ts=1, updated_ts=9000, line=f"job-{at}", miner=None, cap=99, tries=3, pool=9, fee=1, max_fee=50, duration=1200, model="qwen/qwen3-14b", lines=json.dumps([{"id": x} for x in ids]))
        return self.f.view(dict(self.snap([dict(line=x, ts=1000 + i * 10, end_ts=1005 + i * 10) for i, x in enumerate(ids[:at - 1], 1)], st, live="LIVE"), now=9132), "live")
    def test_every_state_fits_the_terminal(self):
        for name, (_, _, title) in self.STATES.items():
            for mode, lines in (("live", 1), ("live", 8), ("watch", 60)):
                v = self.state(name, mode, lines)
                for w in (40, 60, 79, 80, 95, 99, 112, 131, 200):
                    for h in (16, 20, 23, 29, 39, 48, 59, None):
                        s = self.text(v, w, h); W = min(w, 132); at = (name, mode, lines, w, h); text = "\n".join(s)
                        if h: self.assertLessEqual(len(s), h, at)
                        self.assertLessEqual(max(map(len, s)), W, at)
                        for l in s:
                            if l[:1] in tuple("│╭╰├"): self.assertEqual((len(l), l[-1]), (W, dict(zip("│╭╰├", "│╮╯┤"))[l[0]]), at)
                        held = any(r["state"] == "HELD" for r in v["rows"]); musts = [v["badge"][0]] + [v["clock"]] * (w >= 60) + ["HELD: "] * held + [" FLOP at risk: check "] * held
                        musts.append({"DONE": "● DONE: ", "STALE": "● STALE: the run", "NO RUN STATUS": "● no run status"}.get(title, "● LIVE"))
                        if w >= 79 and h != 16: musts.append("SETTLED MAX")
                        if title == "IN SESSION": musts += ["└ ", " / 70:00", "• line-1 in session on "]; self.assertRegex(text, r"│ +line-1 +■ in session .*│\n(│ +│ +│ +│\n)?│ +└ .*LIMIT 2:12 / 70:00 .*┘ +│", at)
                        if title == "WAITING": self.assertRegex(text, r"│ +line-1 +□ waiting .*│\n(│ +│ +│ +│\n)?│ +└ WAITING: .*┘ +│", at)
                        if title not in ("IN SESSION", "WAITING"): self.assertNotIn("└", text, at)
                        for must in musts: self.assertIn(must, text, at)
                        p = self.f.plain(v, w + 1, h, color=True); self.assertTrue("".join(p).isascii()); self.assertLessEqual(len(p), h or len(s), at)
                        if v["key"] and (h or 99) >= 23: self.assertEqual((s[-3:-1], bool(s[-4])), (["", ""], True), at)             # exactly two empty rows above the keys
    def long_run(self, at, lines=60, name="session"):
        """view() of a long job file: the lines before number `at` are settled, `at` is in session, the others are queued."""
        st = dict(phase="in_session", note="x", pid=os.getpid(), started_ts=1, updated_ts=9000, line=f"job-{at}", miner="5MinerAb", cap=99, tries=3, pool=9, fee=1, max_fee=50, duration=1200, model="qwen/qwen3-14b",
                  lines=json.dumps([{"id": f"job-{i}", "guard": None} for i in range(1, lines + 1)]))
        atts = [dict(line=f"job-{i}", ts=1000 + i * 10, end_ts=1005 + i * 10) for i in range(1, at)] + [dict(line=f"job-{at}", state="opening", ts=9000, end_ts=None, completion_tokens=None)]
        if name == "between": atts[-1] = dict(line=f"job-{at}", ts=9000, end_ts=9100); st.update(phase="between", note="settled: settled")
        if name == "done": atts = [dict(line=f"job-{i}", ts=1000 + i * 10, end_ts=1005 + i * 10) for i in range(1, lines + 1)]; st.update(phase="stopped", stop_reason="end of the job file")
        return self.f.view(dict(self.snap(atts, st, live="DONE" if name == "done" else "LIVE"), now=9132), "live")
    def test_lines_keep_the_order_of_the_job_file_and_the_running_one_stays_in_sight(self):
        for lines in (1, 3, 8, 60):
            for at in sorted({1, 2, lines // 2, lines - 1, lines} & set(range(1, lines + 1))):
                for name in ("session", "between", "done"):
                    v = self.long_run(at, lines, name); self.assertEqual([r["i"] for r in v["rows"]] == sorted(r["i"] for r in v["rows"]), lines == 1 or at == 1 and name != "done")        # view() sorts by state
                    for w in (79, 112):
                        for h in (23, 29, 39, 59, None):
                            t = self.table(self.text(v, w, h)); ids = [int(x) for x in re.findall(r"(?m)^│ +job-(\d+) ", "\n".join(t))]; where = (lines, at, name, w, h)
                            self.assertEqual(ids, list(range(ids[0], ids[0] + len(ids))), where); self.assertGreaterEqual(len(ids), min(lines, 3), where)
                            hidden = lines - len(ids); more = [l.strip("│ ") for l in t if "more line" in l]; above, below = ids[0] - 1, lines - ids[-1]
                            self.assertEqual(more, [f"... {hidden} more line{'s' if hidden > 1 else ''}" + (f": {above} above, {below} below" if above and below else " above" if above else "")] if hidden else [], where)
                            if name == "done": self.assertIn(lines, ids, where); continue                          # after the run: where it stopped
                            self.assertIn(at, ids, where); i = next(i for i, l in enumerate(t) if f" job-{at} " in l)
                            if name == "session": self.assertTrue(any("└ OPENED" in l for l in t[i + 1:i + 3]), where)
                            if lines == 60 and h and 1 < at < 60: self.assertTrue(ids[0] < at < ids[-1], where)     # what came before it, and what comes next
        v = self.long_run(3, 8, "done"); v["rows"][-1]["state"] = "HELD"; long = self.long_run(30, 60, "done"); next(r for r in long["rows"] if r["line"] == "job-9")["state"] = "HELD"
        self.assertIn("■ HELD", "\n".join(self.text(long, 112, 39)))                                        # or what needs a look
    def test_panels_keep_their_place_between_sessions(self):
        def upto(s):                                                           # all above INFO, the last panel: it gets a line when the third job line is over
            s = s[:next((i for i, l in enumerate(s) if l.startswith("── INFO") or i > 1 and set(l) == {"─"}), len(s))]
            while not s[-1]: s = s[:-1]
            return s
        frame = lambda s: [(i, l[:1]) for i, l in enumerate(s) if l[:1] in tuple("╭╰├") or l.startswith("──")]; heads = lambda s: [(i, l) for i, l in enumerate(s) if "MINER  " in l and "LINE" in l]
        for w in (60, 80, 100, 112, 200):
            for h in (*range(16, 64, 4 if w == 80 else 7), 24, 33, None):
                for lines in (6, 8, 60):
                    a = self.text(self.state("session", lines=lines), w, h)
                    for name in ("between", "offers"):
                        b = self.text(self.state(name, lines=lines), w, h); self.assertEqual((len(upto(a)), frame(upto(a)), heads(a)), (len(upto(b)), frame(upto(b)), heads(b)), (name, lines, w, h))
                    for name in ("wallet", "pool", "fee"):             # the table has the sentence, so STATUS has a row less
                        b = self.text(self.state(name, lines=lines), w, h); n = len(a) - len(b); self.assertIn(n, (0, 1), (name, lines, w, h)); k = next(i for i, l in enumerate(a) if l[:1] == "╰") + 1; self.assertEqual((frame(a[:k + 4]), heads(a)), (frame(b[:k + 4]), heads(b)), (name, lines, w, h))
                for at in (1, 2, 30, 59, 60):                          # (after the first sessions LOG still gets longer)
                    a, b = (self.text(self.long_run(at, 60, name), w, h) for name in ("session", "between")); k = next((i for i, l in enumerate(a) if l.startswith("── LOG")), len(a)) + 1 if at < 3 else None
                    self.assertEqual(frame(upto(a[:k])), frame(upto(b[:k])), (at, w, h))
    def test_the_line_in_session_is_expanded_in_the_table(self):
        row = lambda w, v=None: next(l for l in self.text(v or self.session(), w) if "└ " in l).strip("│ ")
        for w, n in ((132, 19), (112, 9), (104, 5)): self.assertRegex(row(w), rf"^└ OPENED \d\d:\d\d:\d\d   ESCROW CAP 0\.9   LIMIT 2:12 / 70:00   EXPLORER –        TIME USED: ■( [■□]){{{n - 1}}} +┘$")
        for w in (103, 90, 87): self.assertRegex(row(w), r"^└ OPENED \d\d:\d\d:\d\d   LIMIT 2:12 / 70:00   EXPLORER –        TIME USED: ■( □){4,} +┘$")       # the escrow cap is in the row above too
        for w in (86, 79, 70): self.assertRegex(row(w), r"^└ OPENED \d\d:\d\d:\d\d   LIMIT 2:12 / 70:00   TIME USED: ■( □){4,} +┘$")
        for w in (60, 50): self.assertRegex(row(w), r"^└ LIMIT 2:12 / 70:00   TIME USED: ■( □){4,} +┘$")
        for w in (40, 60, 79, 112, 200):
            v = self.session(); v["info"] = [([(t.replace(" of 70:00", ""), st) for t, st in ps], standing) for ps, standing in v["info"]]; text = "\n".join(self.text(v, w))
            self.assertNotIn("TIME USED", text); self.assertNotIn("LIMIT", text); self.assertRegex(row(w, v), r"^└ .*TOOK 2:12(   EXPLORER –)? +┘$")             # no limit: no bar, none made up
        for name in self.STATES:
            for w, h in ((60, 23), (80, 30), (112, 60), (112, None), (200, 60)):
                title = self.STATES[name][2]; tint = {"IN SESSION": "@run", "WAITING": "@wait"}.get(title); s = self.f.screen(self.state(name), w, h); on = []
                for i, ps in enumerate(s):
                    styles = {st.partition("@")[2] for t, st in ps[1:-1]} if ps and ps[0][0] == "│" else {""}; self.assertFalse([1 for t, st in (ps if ps and ps[0][0] != "│" else ps[:1] + ps[-1:]) if "@" in st])
                    self.assertEqual(len(styles), 1, (name, w, h, i)); on += [i] if styles != {""} else []; self.assertIn("@" + styles.pop(), ("@", tint))                     # all of the row, between the borders
                self.assertEqual(len(on), 0 if not tint else 3 if (h or 99) > 23 else 2, (name, w, h)); self.assertEqual(on, list(range(on[0], on[0] + len(on))) if on else [])
                if on: self.assertIn("line-1", "".join(t for t, _ in s[on[0]])); self.assertIn("└ ", "".join(t for t, _ in s[on[-1]])); self.assertEqual({st for i in on for t, st in s[i][1:-1] if set(t) & set("│└┘")}, {("amber" if tint == "@wait" else self.f.BORDER) + tint})
    CH = "0x" + "c" * 64; URL = "https://testnet.flopscan.io/channels/" + CH
    def with_channels(self, name, channel=CH, mode="live"):
        """The view of a ledger in which every attempt has this channel, and the view of the same ledger without any."""
        real = self.f.view; seen = []
        with unittest.mock.patch.object(self.f, "view", lambda s, *a: seen.append(s) or real(s, *a)): self.state(name, mode)
        return [real(dict(seen[0], attempts=[dict(x, channel=c) for x in seen[0]["attempts"]]), mode) for c in (channel, None)]
    def links(self, lines): return [(t, t.url) for ps in lines for t, _ in ps if getattr(t, "url", None)]
    def test_the_view_has_one_field_for_the_link(self):
        for name in self.STATES:
            for mode in ("live", "watch"):
                v, bare = self.with_channels(name, mode=mode); want = {r["line"]: self.URL if r["state"] in ("settled", "failed", "HELD", "in session") else None for r in v["rows"]}
                self.assertEqual({r["line"]: r["link"] for r in v["rows"]}, want, name); self.assertEqual({r["link"] for r in bare["rows"]} - {None}, set())
                for r in v["rows"] + bare["rows"]: del r["link"]
                self.assertEqual(v, bare); self.assertNotIn(self.CH[:12], str(v))                           # nothing else in it knows the channel
        for odd in ("0xabc", "0x" + "C" * 64, self.CH + "\n", "0x" + "c" * 60 + "\x1b]8;", "", 7): self.assertEqual({r["link"] for r in self.with_channels("session", odd)[0]["rows"]}, {None}, odd)
        retry = self.f.view(self.snap([dict(line="a", state="failed", channel=self.CH)], dict(phase="waiting_fee", line="a", tries=3, cap=9, lines='[{"id": "a"}]'), live="LIVE"))
        self.assertEqual([(r["state"], r["link"]) for r in retry["rows"]], [("waiting", None)])              # what it waits for is another session
    def test_the_link_says_the_state_of_the_channel(self):
        """"Finalized" on the explorer's page is about the block, not the session: so the link itself says whether the channel is open or paid, in the same room."""
        v, _ = self.with_channels("session"); row = lambda v, links, w=112: next("".join(t for t, _ in ps) for ps in self.f.screen(v, w, None, links=links) if any("EXPLORER" in t for t, _ in ps))
        for state, linked, plain in ((None, "tx ↗   ", "–      "), ("open", "open ↗ ", "open   "), ("paid", "paid ↗ ", "paid   ")):
            x = dict(v, chain=state); self.assertIn("EXPLORER " + linked, row(x, True)); self.assertIn("EXPLORER " + plain, row(x, False)); self.assertEqual({row(x, l).index("TIME USED") for l in (True, False)}, {row(v, True).index("TIME USED")})
            self.assertEqual([(str(t), t.url) for ps in self.f.screen(x, 112, None, links=True) for t, _ in ps if getattr(t, "url", None) and "↗" in t], [(linked.strip(), self.URL)])
        st = dict(phase="in_session", pid=os.getpid(), started_ts=1, updated_ts=9, line="a", miner="5MinerAb", tries=3, cap=9, duration=1200, lines='[{"id": "a"}]', chain="open"); att = [dict(line="a", state="opening", ts=100, end_ts=None)]
        self.assertEqual([self.f.view(self.snap(att, dict(st, **k), live=live))["chain"] for k, live in (({}, "LIVE"), (dict(chain=None), "LIVE"), (dict(phase="between"), "LIVE"), ({}, "DONE"), ({}, "STALE"))], ["open", None, None, None, None])
    def test_the_link_to_the_explorer(self):
        for name in self.STATES:
            v, bare = self.with_channels(name)
            for w in (40, 60, 80, 86, 87, 103, 104, 112, 132):
                for h in (16, 23, 40, None):
                    s = self.f.screen(v, w, h, links=True); flat = lambda lines: ["".join(t for t, _ in ps) for ps in lines]; text = flat(s); got = self.links(s); at = (name, w, h)
                    self.assertEqual({u for _, u in got} - {self.URL}, set()); self.assertNotIn("0xc", "".join(text)); self.assertNotIn("http", "".join(text)); rows = self.table(text)
                    words = [w_ for l in rows for w_ in re.findall(r"(?:■ )(settled|failed|HELD|in session)", l)]; detail = name == "session" and w >= 87
                    self.assertEqual(sorted(t for t, _ in got), sorted(words + ["tx ↗"] * detail), at)           # the state of each line, and the one in the detail line
                    self.assertEqual({st for ps in s for t, st in ps if t == "tx ↗"}, {"link@run"} if detail else set())
                    for off in (self.f.screen(v, w, h), self.f.screen(bare, w, h, links=True)):               # no links here, or none known yet: a dash, as wide
                        self.assertEqual(self.links(off), []); self.assertEqual(flat(off), [l.replace("tx ↗", "–   ") for l in text], at)
                        self.assertEqual(sum("EXPLORER –  " in l for l in flat(off)), int(detail), at); self.assertNotIn("link", {st.split("@")[0] for ps in off for _, st in ps})
                    for color in (False, True): self.assertNotRegex("".join(self.f.plain(v, w + 1, h, color)), r"\x1b\]|http|0xc")
    def test_which_terminals_get_links(self):
        for env, want in (({}, False), (dict(TERM_PROGRAM="Apple_Terminal"), False), (dict(TERM="xterm-256color"), False), (dict(TERM_PROGRAM="iTerm.app"), True), (dict(TERM_PROGRAM="vscode"), True), (dict(TERM_PROGRAM="ghostty"), True),
                          (dict(TERM="xterm-kitty"), True), (dict(VTE_VERSION="7200"), True), (dict(VTE_VERSION="4602"), False), (dict(VTE_VERSION="x"), False), (dict(WT_SESSION="1"), True), (dict(TERM_PROGRAM="iTerm.app", TMUX="/x,1,0"), False),
                          (dict(TERM_PROGRAM="tmux", TERM="tmux-256color"), False), (dict(VTE_VERSION="7200", TERM="screen"), False), (dict(TERM_PROGRAM="Apple_Terminal", FORCE_HYPERLINK="1"), True), (dict(TMUX="x", FORCE_HYPERLINK="1"), True),
                          (dict(TERM_PROGRAM="vscode", FORCE_HYPERLINK="0"), False), (dict(TERM_PROGRAM="vscode", FORCE_HYPERLINK=""), True)):
            with unittest.mock.patch.dict(os.environ, env, clear=True): self.assertIs(self.f.links_ok(), want, env)
    @unittest.skipUnless(HAVE_RICH, "rich is not installed (optional)")
    def test_rich_writes_links_only_where_they_work(self):
        from rich.console import Console
        sys.path.insert(0, os.path.dirname(TOOL)); import floponce_ui
        for system in ("truecolor", "256", "standard"):
            for no_color in (False, True):
                out = {}
                for links in (True, False):
                    c = Console(file=io.StringIO(), width=116, height=60, color_system=system, force_terminal=True, no_color=no_color, _environ={})
                    c.print(floponce_ui.frame(lambda w, h: self.f.screen(self.with_channels("session")[0], w - 1, h - 1, links=links), c)); out[links] = c.file.getvalue()
                opened = re.findall(r"\x1b\]8;id=\d+;([^\x1b]+)\x1b\\(?:\x1b\[([\d;]*)m)?([^\x1b]+)(?:\x1b\[0m)?\x1b\]8;;\x1b\\", out[True]); at = (system, no_color)
                self.assertEqual([(u, t) for u, _, t in opened], [(self.URL, t) for t in ("in session", "tx ↗", "settled", "HELD", "failed")], at); self.assertNotIn("\x1b]", out[False])
                self.assertEqual([bool(re.search(r"(^|;)4(;|$)", sgr)) for _, sgr, _ in opened], [False, True, False, False, False], at)          # only the one in the detail line is underlined
                strip = lambda x: re.sub(r"\x1b\]8;[^\x1b]*\x1b\\|\x1b\[[\d;]*m", "", x); self.assertEqual(strip(out[True]).replace("tx ↗", "–   "), strip(out[False]), at)
    def test_the_running_view_links_where_the_terminal_can(self):
        v = self.with_channels("session")[0]
        for ok in (True, False):
            got = []; ui = unittest.mock.Mock(); ui.live = lambda lines, mode: got.extend(lines(112, 60)) or ui
            with unittest.mock.patch.object(self.f, "rich_ui", lambda: ui), unittest.mock.patch.object(self.f, "links_ok", lambda: ok), unittest.mock.patch.object(self.f, "snapshot", lambda p: dict(attempts=[])), \
                 unittest.mock.patch.object(self.f, "view", lambda *a: v): self.f.live_view("l.db", False, "live", self.f.Keys())
            self.assertEqual(bool(self.links(got)), ok)
    def test_time_tiles(self):
        for w in (79, 112, 200):
            for used in (0, 132, 900, 4199, 4200, 4260):
                s = self.text(self.session(used), w); l = next(l for l in s if "TIME USED" in l); tiles = re.search("[■□][■□ ]*[■□]", l).group(); full = tiles.count("■"); n = len(tiles.split())
                self.assertEqual(tiles, " ".join("■" * full + "□" * (n - full))); self.assertEqual(full, n if used >= 4200 else n * used // 4200 + 1, (w, used))       # the share of the limit that is used, then the current tile
                styles = [st for ps in self.f.screen(self.session(used), w) if any(t == "TIME USED: " for t, _ in ps) for t, st in ps if t.strip() in ("■", "□")]
                self.assertEqual(styles, ["white@run"] * n if used >= 4200 else ["white@run"] * (full - 1) + ["cyan@run"] + ["tile@run"] * (n - full))
                self.assertIn(" ".join("#" * full + "." * (n - full)), "\n".join(self.f.plain(self.session(used), w + 1)))      # without colour
    def test_the_figures_fit_with_a_long_model_and_ledger_name(self):
        for w in (40, 60, 79, 99, 112):
            v = dict(self.session(), model="qwen3-coder-30b-a3b-instruct", db="my-long-ledger-name.db"); s = self.text(v, w); self.assertLessEqual(max(map(len, s)), w); self.assertTrue(s[3].startswith("SETTLED MAX"))
            if w >= 79: self.assertRegex(s[4], r"^1\.0 FLOP +4/20( opened)? +70( eligible)? +12\.3x +qwen3-c\S* +my-long\S*$"); self.assertEqual(s[3].split()[-2:], ["MODEL", "DB"])
            if w == 112: self.assertIn("qwen3-coder-30b-a3b-instruct", s[4])
    def test_miners_and_log_have_columns(self):
        for w in (79, 112):
            sec = self.sections(self.text(self.session(), w)); self.assertEqual(sec["RECENT MINERS"], ["5MinerAb    1   in session      1   held            1   settled", "5MinerGo    1   refused", "5MinerFa    1   failed"])
            log = sec["LOG"]; at = {re.search(r"escrow cap|SESSION_FAILED|\"", l).start() for l in log}; self.assertEqual(at, {len("00:00:00  line-1  ") + (32 if w == 112 else 26)})
            self.assertRegex(log[0], r"^\d\d:\d\d:\d\d  line-1  opened on 5MinerAb +escrow cap 0\.9$")
        v = dict(self.session(), log=[("12:00:00", "l", "failed: SESSION_FAILED: " + "word " * 40)])
        for w in (60, 79, 112, 132): l = self.sections(self.text(v, w))["LOG"][0]; self.assertRegex(l, r'SESSION_FAILED  "wo.*…"$'); self.assertLessEqual(len(l), w)       # cut inside the quotation marks
    def test_between_sessions_says_how_the_last_one_ended(self):
        for w, h in ((60, 30), (112, 60)):
            t = "\n".join(self.text(self.state("between"), w, h)); self.assertIn("between sessions: last session settled", t); self.assertNotIn("settled: settled", t)
    def keyed(self, name, mode="live", lines=8, stop_file="x", asked=False, clear=False):
        """view() with the keys of a terminal; clear: c was pressed on this very screen."""
        k = self.f.Keys(stop_file); k.fd = 0; view = self.f.view
        def capture(s, m):
            k.seen = s["attempts"]; clear and k.press("c"); rs = s["status"]
            if asked and rs and self.f.ASKED not in (rs.get("note") or ""): rs["note"] = f"{rs['note']}; {self.f.ASKED} 12:00:00; it is finishing its sessions"
            return view(s, m, k)
        with unittest.mock.patch.object(self.f, "view", capture): return self.state(name, mode, lines)
    def test_the_footer_lists_the_keys_that_do_something_and_fits(self):
        for name, (_, _, title) in self.STATES.items():
            for mode in ("live", "watch"):
                for asked in (False, True):
                    for clear in (False, True):
                        v = self.keyed(name, mode, asked=asked, clear=clear); wallet = name == "wallet" and mode == "live"
                        self.assertEqual(v["key"], self.state(name, mode)["key"])                      # as before: the first key only
                        self.assertEqual([k for k, _, _ in v["keys"]], (["k"] if wallet else []) + ["c"] if v["key"] else [])
                        for w in (40, 46, 60, 68, 79, 99, 112, 200):
                            for h in (16, 20, 23, 30, 40, 60, None):
                                s = self.text(v, w, h); at = (name, mode, asked, clear, w, h)
                                if w >= 60 and h: self.assertLessEqual(len(s), h, at)
                                if not v["key"]: self.assertNotIn("clear the log", s[-1]); continue
                                log = any(l.startswith("── LOG") for l in s); last = s[-1]; self.assertLessEqual(len(last), w, at); self.assertNotIn("…", last)
                                self.assertTrue(last.startswith(f" {v['key'][0]}  {v['key'][1].split()[0]}"), at); self.assertEqual(" c  clear" in last, log, at)
                                self.assertEqual((" k  asked" in last, " k  ask" in last), (wallet and asked, wallet), at)
                                if w >= 68: self.assertEqual(f"{'asked' if asked else 'ask'} for the wallet" in last, wallet, at)
                                if h is None or h >= 23: self.assertEqual(s[-3:-1], ["", ""], at)
        self.assertEqual(self.keyed("wallet", stop_file=None)["keys"], [("c", "clear the log", True)])
        self.assertEqual(self.keyed("wallet", asked=True)["keys"][0], ("k", "asked for the wallet", False))
        chip = lambda asked: next(st for t, st in self.f.screen(self.keyed("wallet", asked=asked), 112)[-1] if t == " k "); self.assertEqual((chip(False), chip(True)), ("chip", "chip"))
    def test_a_cleared_log_hides_what_was_there_and_shows_what_comes(self):
        st = dict(phase="in_session", pid=os.getpid(), started_ts=1, updated_ts=190, line="b", miner="5MinerAb", cap=20, tries=3, duration=1200, model="qwen/qwen3-14b",
                  lines=json.dumps([{"id": x, "guard": None} for x in "abcdefgh"]))
        a, b = dict(line="a"), dict(line="b", state="opening", end_ts=None, ts=170); k = self.f.Keys(); k.fd = 0
        see = lambda *atts: self.f.view(self.snap(atts, st, live="LIVE"), "live", k)
        v = see(a, b); self.assertEqual((len(v["log"]), v["log_cleared"]), (3, None)); k.seen = self.snap([a, b])["attempts"]; k.press("c")
        v = see(a, b); self.assertEqual(v["log"], []); self.assertRegex(v["log_cleared"], r"^\d\d:\d\d:\d\d$")
        self.assertEqual(self.f.doing(v), "IN SESSION"); self.assertEqual([r["state"] for r in v["rows"][:2]], ["in session", "settled"]); self.assertEqual(v["metrics"][0][1], "1.0 FLOP")
        done = dict(b, state="settled", end_ts=180); v = see(a, done); self.assertEqual([(l, x.split(",")[0]) for _, l, x in v["log"]], [("b", "settled")])      # ended after the press: new
        more = [dict(line=x, ts=200 + i, end_ts=210 + i) for i, x in enumerate("cdefgh")]
        log = lambda v, h=80: (lambda s: s[next(i for i, l in enumerate(s) if l.startswith("── LOG")) + 1:next(i for i, l in enumerate(s) if l.startswith("── INFO"))])(self.text(v, 112, h))
        for n, rows in ((0, 2), (1, 4), (2, 5), (6, 5)):                # no blank rows but the two between panels; the note goes once five newer entries are there
            got = log(see(a, done, *more[:n])); self.assertEqual((len(got), got[rows:], "" in got[:rows]), (rows + 2, ["", ""], False), n)
            self.assertEqual([i for i, l in enumerate(got) if "log cleared on this screen; the ledger keeps every entry" in l], [rows - 1] if n < 2 else [], n)
        for name in self.STATES:                                      # nothing above the LOG moves
            for w in (60, 100, 112, 200):
                for h in (23, 30, 40, 48, 52, 60, None):
                    s, c = self.text(self.keyed(name), w, h), self.text(self.keyed(name, clear=True), w, h); top = next((i for i, l in enumerate(s) if l.startswith("── LOG")), len(s))
                    self.assertEqual(s[:top], c[:top], (name, w, h)); self.assertLessEqual(len(c), len(s))
    def test_the_wait_for_the_wallet_is_said_under_the_waiting_line(self):
        busy = "another program is using this wallet; starts when it finishes"; at = "asked the other program at 16:20:11; it is finishing its sessions"; hint = "k asks the other program to finish"
        for used in ("0:00", "9:59", "59:58", "600:07"):
            for new, asked, stop_file, says in ((None, False, "x", hint), (None, False, None, None), (at, True, "x", at), ("could not ask the other program (PermissionError)", False, "x", "could not ask the other program (PermissionError)")):
                with unittest.mock.patch.dict(self.STATES, wallet=("waiting_wallet", f"{busy} ({used})" + (f"; {new}" if new else ""), "WAITING")):
                    for mode in ("live", "watch"):
                        v = self.keyed("wallet", mode, stop_file=stop_file, asked=asked); says_ = None if says == hint and mode == "watch" else says
                        for w in (40, 46, 54, 61, 79, 87, 99, 112, 200):
                            for h in (16, 23, 30, 39, 59, None):
                                for s, glyph in ((self.text(v, w, h), "◷ "), (self.f.plain(v, w + 1, h), "")):
                                    text = "\n".join(s); where = (used, says, mode, w, h, glyph); row = next(l for l in s if "WAITING: " in l); waited = f"({glyph}{used})"; end = "┘" if glyph else "+"
                                    self.assertEqual((text.count("WAITING"), text.count(waited), row.count(waited), len(re.findall("another program is using| in use ", text))), (1, 1, 1, 1), where)
                                    self.assertEqual(len(row), min(w, 132), where); self.assertRegex(row, rf"\) +[{end}] +[│|]$", where); self.assertNotRegex(row, "[…~]")
                                    room = min(w, 132) - 2 - (4 if min(w, 132) >= 80 else 2) - 4; full = [x for x in (busy, busy.split(";")[0], "wallet in use", "in use") if len(f"WAITING: {x} {waited}") <= room]
                                    self.assertIn(f" WAITING: {full[0]} {waited} ", row, where)                       # the longest one that fits
                                    self.assertEqual(sum((says_ or hint)[:28] in l for l in s if l[:2] in ("• ", "* ")), 1 if says_ else 0, where)        # STATUS has only what is new
        with unittest.mock.patch.dict(os.environ, FLOPONCE_ICONS="none"): self.assertIn("finishes (1:24) ", "\n".join(self.text(self.state("wallet"))))
        with unittest.mock.patch.dict(os.environ, FLOPONCE_ICONS="nerd"): self.assertIn("finishes (\U000f0150 1:24) ", "\n".join(self.text(self.state("wallet"))))
        for name, says in (("pool", "2 eligible offers (< 3); waiting 120 s"), ("fee", "fee multiplier 60.0x > 50x; waiting 120 s")): self.assertIn(f"└ WAITING: {says} ", "\n".join(self.text(self.state(name), 60)))      # the other waits too
    def test_borders_have_the_colour_of_the_logo_and_the_table_of_a_wait_is_orange(self):
        f = self.f; self.assertEqual(f.LOGO_O, f.BORDER)
        for name in self.STATES:
            for w, h in ((60, 16), (80, 23), (112, 29), (112, None), (200, 60)):
                s = f.screen(self.state(name), w, h); frames = {st.partition("@")[0] for ps in s if ps and ps[0][0][:1] in tuple("│╭╰├") for t, st in ps if set(t) & set("│╭╮╰╯├┤└┘")}
                self.assertEqual(frames, {"amber" if self.STATES[name][2] == "WAITING" else f.BORDER}, (name, w, h)); self.assertEqual([t for t, st in s[0] if st.lower() == f.BORDER], ["o", "o"])
                self.assertEqual({st for ps in s if ps and not ps[0][0][:1] in tuple("│╭╰├") for t, st in ps if "──" in t} | {f.BORDER}, {f.BORDER})      # and every section's rule
        if HAVE_RICH:
            sys.path.insert(0, os.path.dirname(TOOL)); import floponce_ui
            for style, _ in floponce_ui.STYLE.values(): self.assertEqual(style[f.LOGO_O.upper()].split()[-1], style[f.BORDER]); self.assertTrue(style["warn"].endswith(" on " + style["amber"]))     # the orange of the badge
    def test_the_name_is_two_rows_high_where_a_row_is_free(self):
        f = self.f; text = lambda s: ["".join(t for t, _ in ps) for ps in s]; seen = set(); words = lambda s: [ps for ps in s if re.search(r"\w|─", "".join(t for t, _ in ps))]
        self.assertEqual(text([[(t, "") for t in r] for r in f.LOGO]), ["█▀▀ █   █▀█ █▀█ █▀█ █▄ █ █▀▀ █▀▀", "█▀  █▄▄ █▄█ █▀▀ █▄█ █ ▀█ █▄▄ ██▄"])
        for name in self.STATES:
            for mode in ("live", "watch"):
                for lines in (1, 8, 60):
                    v = self.state(name, mode, lines)
                    for w in (40, 60, 79, 112, 200):
                        whole = len(f.screen(v, w))
                        for h in (None, 16, 30, 37, 45, 60, 120):
                            at = (name, mode, lines, w, h); one, s = f.screen(v, w, h), f.screen(v, w, h, tall=True); W = max(map(len, text(one))); tall = s[0][0][0].startswith("█"); seen.add(tall)
                            fits = 32 + 3 + len(v["badge"][0]) + 2 + len("◷ " + v["clock"]) < W
                            if not tall:                                # too narrow, or no row to spare: exactly the screen as before
                                self.assertEqual(s, one, at); self.assertFalse(fits and (h is None or h > whole + 12), at); continue
                            self.assertTrue(fits, at); self.assertEqual(words(s[2:]), words(one[1:]), at); self.assertLessEqual(len(s), min(h or 999, len(one) + 1), at)      # one row more, and at most empty ones go for it
                            if h: self.assertNotIn("more line", "\n".join(text(s)), at)
                            self.assertEqual([t for ps in s[:2] for t, st in ps if st == f.BORDER], ["█▀█"] * 2 + ["█▄█"] * 2, at)         # both o's, in the colour of the borders
                            self.assertEqual({st for ps in s[:2] for t, st in ps if set(t) & set("█▀▄")}, {"white", f.BORDER}, at)
                            self.assertEqual(s[1][len(f.LOGO[1]):], one[0][5:7] + [(one[0][7][0][24:], "")] + one[0][8:], at); self.assertEqual(len(text(s)[1]), W, at)   # the badge and the clock: text, on its lower row
        self.assertEqual(seen, {True, False}); v = self.state("session"); self.assertEqual(f.screen(v, 112, art=False, tall=True), f.screen(v, 112, art=False))
        v = self.state("finished"); whole = f.screen(v, 112); h = len(whole); s = f.screen(v, 112, h, tall=True)       # just high enough for the screen with one row: an empty row above LOG goes
        self.assertEqual(f.screen(v, 112, h), whole); self.assertTrue(s[0][0][0].startswith("█")); self.assertEqual((len(s), words(s[2:])), (h, words(whole[1:])))
        for lines in (1, 8, 20):                                        # a session that starts, ends or waits doesn't change it
            for h in range(16, 90, 3): self.assertEqual(len({f.screen(self.state(name, lines=lines), 112, h, tall=True)[0][0][0] for name in ("session", "between", "offers", "wallet", "fee", "pool")}), 1, (lines, h))
    def test_the_empty_lines_between_the_panels(self):
        log = lambda s: next((i for i, l in enumerate(s) if l.startswith("── LOG")), None)
        for name in self.STATES:
            for mode in ("live", "watch"):
                for w in (40, 60, 79, 112, 200):
                    for lines in (1, 8, 60):
                        v = self.state(name, mode, lines); s = self.text(v, w); at = (name, mode, w, lines); self.assertEqual((s[1][:1], s[2]), ("─", ""), at)
                        blank = {l.split()[1]: next(k for k in range(9) if s[i - k - 1]) for i, l in enumerate(s) if l.startswith("── ")} | {"table": next(k for k in range(9) if s[next(i for i, l in enumerate(s) if l[:1] == "╭") - k - 1])}
                        self.assertEqual(blank, {"table": 2, "STATUS": 2, "RECENT": 2, "LOG": 3, "INFO": 2}, at)                 # two, and one more above LOG
                    high = self.text(v := self.state(name, mode), w, 200); i = log(high); h = next(h for h in range(len(high), 200) if self.text(v, w, h) == high)
                    self.assertLessEqual(h - len(high), 5 - min(5, max(1, len(v["log"]))) + (name in ("wallet", "pool", "fee")) + (3 - len(v["insights"])) * (name in self.LIVE and name != "dry"), at)      # at most the rows that a longer LOG, STATUS or INFO would need
                    self.assertEqual(self.text(v, w, h - 1), high[:i - 1] + high[i:], at)                                                       # one row less: that line goes, and nothing else
    def test_recent_miners_line_up(self):
        """The counts and the states start in the same columns on every row, in every state and at every width. What doesn't fit goes, pair by pair."""
        v = dict(self.session(), miners=[("5TestGhi", "2 settled 1 failed"), ("5DemoAbc", "1 held 1 refused 1 settled"), ("5MockJkl", "2 settled")])
        self.assertEqual(self.sections(self.text(v))["RECENT MINERS"], ["5TestGhi    2   settled         1   failed", "5DemoAbc    1   held            1   refused         1   settled", "5MockJkl    2   settled"])
        tally = [("5TestGhi", "1 in session 12 settled 3 failed 1 held"), ("5DemoAbc", "1 held 1 refused 1 settled"), ("5MockJkl", "10 settled 2 held"), ("5FakeDef", "3 failed")]
        for name in self.STATES:
            v = dict(self.state(name), miners=tally)
            for w in (40, 46, 47, 60, 80, 100, 112, 200):
                for rows in (self.sections(self.text(v, w))["RECENT MINERS"], self.sections(self.f.plain(v, w + 1))["RECENT MINERS"]):
                    self.assertEqual(len(rows), 4)
                    for l, (m, d) in zip(rows, tally):
                        pairs = re.findall(r"(\d+) (\D+?)(?= \d|$)", d); upto = lambda n: (m + "".join(f"   {k:>2}   {what:<12}" for k, what in pairs[:n])).rstrip()
                        self.assertEqual(l, upto(max(n for n in range(1, len(pairs) + 1) if n == 1 or len(upto(n)) <= min(w, 132))), (name, w))
                        ends = [x.end() for x in re.finditer(r"\d+(?=   [a-z])", l)]; self.assertEqual(ends, [13 + 20 * i for i in range(len(ends))])
    def test_a_line_that_has_not_run_is_shown_as_queued(self):
        st = dict(phase="stopped", stop_reason="end of the job file", cap=20, tries=3, lines=json.dumps([{"id": i, "guard": None} for i in ("a", "not run", "c")]))
        done = self.f.view(self.snap([dict(line="a")], st)); live = self.session()
        self.assertEqual([r["state"] for r in done["rows"]], ["settled", "not run", "not run"])           # the view's own key stays
        self.assertIn(("2 not run", "not run"), done["counts"])
        for v, count in ((done, "1 settled, 2 queued"), (live, "2 queued")):
            for w in (60, 72, 80, 100, 112, 160, 200):
                for h in (16, 23, 40, 60, None):
                    s = self.text(v, w, h); text = "\n".join(s); at = (count, w, h)
                    self.assertLessEqual(max(map(len, s)), min(w, 132), at); self.assertNotRegex(re.sub(r"(?m)^│ +not run ", "", text), "not run", at)
                    for out in (text, "\n".join(self.f.plain(v, w + 1, h))):
                        if v is done: self.assertRegex(out, r"c +\S queued +0/3 ", at)                    # the state column, not cut off
                        if w >= 112 and (h or 99) >= 40: self.assertIn(count, out, at)
        self.assertRegex("\n".join(self.text(live)), r"line-8 +□ queued +0/3 ")
        self.assertRegex("\n".join(self.text(done)), r"not run +□ queued +0/3 ")                            # a line's own id is never reworded
    def later_run(self, *more, keys=None, mode="live", **st):
        """view() of a run that began over the ledger of an earlier one, which failed, paid, failed and failed. `more`: other attempts; `st` changes run_status, or `live`."""
        late = "CLI still running after 1800 s (stopped): check the wallet's channels"; old = [
            dict(line="summary", state="failed", miner="5DemoAbc", detail=late, ts=1000, end_ts=2800), dict(line="rewrite", state="noffer", miner="5FakeDef", detail="no live signed offer", ts=2810, end_ts=2820),
            dict(line="rewrite", detail="cooperative settlement outcome unknown", miner="5TestGhi", ts=2830, end_ts=3116, completion_tokens=None), dict(line="translation", state="failed", miner="5MockJkl", detail=late, ts=3120, end_ts=4920),
            dict(line="questions", state="failed", miner="5FakeMno", detail="direct session failed", ts=4930, end_ts=6715)]
        rs = dict(dict(phase="waiting_wallet", note=f"{self.f.WALLET_BUSY} (1:08)", pid=os.getpid(), started_ts=50000, updated_ts=50068, line="summary", cap=7, tries=2, max_fee=50, duration=1200, model="m",
                       lines=json.dumps([{"id": x} for x in ("summary", "rewrite", "translation", "questions")])), **st)
        live = rs.pop("live", "LIVE"); return self.f.view(dict(self.snap(old + list(more), rs, live=live), now=50068), mode, keys)
    def brief(self, v): return {r["line"]: (r["state"], r["try_"], r["note"]) for r in v["rows"]}
    def test_a_new_run_does_not_show_what_an_earlier_one_did_as_its_own(self):
        v = self.later_run(); wait = ("1/2", "earlier try failed: time limit reached")
        self.assertEqual(self.brief(v), {"summary": ("waiting", *wait), "rewrite": ("paid", "1/2", "earlier run: paid, no reply received"), "translation": ("not run", *wait), "questions": ("not run", "1/2", "earlier try failed: direct session failed")})
        self.assertEqual([(r["miner"], r["max"], r["took"], r["tokens"], r["link"]) for r in v["rows"] if r["line"] != "rewrite"], [("–", "–", "–", "–", None)] * 3)      # nothing of the old session
        self.assertEqual((v["progress"], v["counts"]), ("1 of 4 runnable lines finished", [("1 paid", "paid"), ("3 not run", "not run")])); self.assertEqual((v["miners"], v["log"], v["insights"]), ([], [], []))
        for w in (112, 132):
            s = self.text(v, w); sec = self.sections(s); self.assertIn("1 of 4 lines finished  ·  1 paid, 3 queued", sec["STATUS"][0]); self.assertEqual((sec["RECENT MINERS"], sec["LOG"]), (["nothing in this run yet"],) * 2); self.assertNotRegex("\n".join(s), "failures|refused| failed, ")
        for h in range(16, 60): self.assertLessEqual(len(self.text(v, 112, h)), h)
        self.assertTrue("\n".join(self.f.plain(v, 113)).isascii())
    def test_a_line_that_the_run_still_opens_is_queued_whatever_came_before(self):
        said = lambda *xs, **st: self.brief(self.later_run(*(dict(dict(line="new", ts=7000 + i, end_ts=7001 + i), **x) for i, x in enumerate(xs)), **dict(dict(tries=3, lines='[{"id": "summary"}, {"id": "new"}]'), **st)))["new"]
        fail, late, back, gone = dict(state="failed", detail="boom"), dict(state="failed", detail="turn 2 timed out"), dict(state="refunded", detail=self.f.REFUNDED), dict(state="noffer", detail="no live signed offer")
        for xs, want in (((fail,), ("1/3", "earlier try failed: boom")), ((fail, late), ("2/3", "2 earlier tries failed, last: miner timed out")), ((late, gone, back), ("1/3", "earlier try failed: miner timed out")), ((dict(state="failed", detail=None),), ("1/3", "earlier try failed")),
                         ((back,), ("0/3", "earlier session refunded")), ((gone,), ("0/3", "earlier open refused (not a try)")), ((gone, gone), ("0/3", "2 earlier opens refused (not a try)")), ((), ("0/3", ""))):
            for st in (dict(), dict(phase="starting", line=None), dict(phase="in_session"), dict(phase="stopped", live="DONE"), dict(live="STALE")): self.assertEqual(said(*xs, **st), ("not run", *want), (xs, st))      # also once the run is over: it never came to this line
            for phase, state in (("reading_offers", "next"), ("waiting_fee", "waiting"), ("between", "next")): self.assertEqual(said(*xs, line="new", phase=phase), (state, *want), (xs, phase))
            self.assertEqual(said(*xs, line="new", phase="stopped", live="DONE"), ("not run", *want), xs)               # stopped in the wait before it
        self.assertEqual(said(fail, fail, fail), ("failed", "3/3", "earlier run: gave up: boom")); self.assertEqual([said(fail, tries=n)[:2] for n in (1, 0)], [("failed", "1/1"), ("failed", "1")])           # no try left: not opened again
        self.assertEqual(said(fail, fail, fail, line="new", phase="between")[0], "failed")                              # nor when the run passes it
        for state, detail in (("unknown", "killed"), ("opening", None)): self.assertEqual(said(dict(state=state, detail=detail))[0], "HELD")                               # the run before crashed: held until the chain knows
        self.assertEqual(said(dict(reply_note=None)), ("settled", "1/3", "earlier run: reply accepted")); self.assertEqual(said(fail, lines='[{"id": "new", "guard": "too big"}]'), ("skipped", "–", "too big"))
    def test_what_this_run_did_is_shown_as_before(self):
        now_ = lambda **x: dict(dict(line="summary", miner="5MinerNow", ts=50010, end_ts=50050), **x); fail = now_(state="failed", detail="turn 1 timed out"); back = dict(line="l0", state="refunded", detail=self.f.REFUNDED, ts=900, end_ts=950, chain_ts=50040)
        v = self.later_run(fail, line="translation"); b = self.brief(v); self.assertEqual((b["summary"], b["translation"][0]), (("failed", "2/2", "gave up: turn 1 timed out"), "waiting"))
        self.assertEqual(v["miners"], [("5MinerNo", "1 failed")]); self.assertEqual([(l, x.split(",")[0]) for _, l, x in v["log"]], [("summary", "failed: turn 1 timed out"), ("summary", "opened on 5MinerNo")]); self.assertEqual(v["progress"], "2 of 4 runnable lines finished")
        v = self.later_run(now_(), line="translation"); self.assertEqual(self.brief(v)["summary"], ("settled", "2/2", "reply accepted; 1 earlier try failed"))
        v = self.later_run(now_(state="noffer", detail="no live signed offer"), phase="stopped", live="DONE"); self.assertEqual(self.brief(v)["summary"], ("refused", "1/2", "1 open refused before a channel (not a try); a new run tries again"))      # not last night's failure
        v = self.later_run(back, line="questions", lines='[{"id": "l0"}, {"id": "questions"}]'); self.assertEqual(self.brief(v)["l0"], ("refunded", "0/2", "earlier run: escrow is back; a new run tries again")); self.assertEqual([(l, x) for _, l, x in v["log"]], [("l0", "refunded, the escrow came back")])      # the run had passed it; the chain said so during this run
        twice = [now_(state="failed", detail="turn 1 timed out", line=x) for x in ("summary", "translation")]; self.assertEqual([[x for x in self.later_run(*xs)["insights"] if "failures" in x] for xs in ((fail,), twice)], [[], ["2 of 2 failures: miner timed out."]])
    def test_a_run_that_ended_shows_its_own_results(self):
        v = self.later_run(phase="stopped", live="DONE", stop_reason="interrupted (Ctrl-C)"); s = self.sections(self.text(v, 132))                 # nothing opened: no old results in the last picture either
        self.assertIn("1 of 4 lines finished  ·  1 paid, 3 queued", s["STATUS"][0]); self.assertEqual((s["RECENT MINERS"], s["LOG"], v["insights"]), (["nothing in this run"], ["nothing in this run"], []))
        v = self.later_run(phase="between", dry_run=1, line="questions", note="dry run: would open on 5MinerAb, escrow 0.9"); self.assertEqual([r["state"] for r in sorted(v["rows"], key=lambda r: r["i"])], ["not run", "paid", "not run", "next"])      # a dry run opens nothing, so the lines stay queued
    def test_lines_of_another_job_file_are_not_counted_in_this_run(self):
        v = self.later_run(dict(line="other", ts=900), dict(line="lost", state="failed", detail="boom", ts=910), dict(line="stuck", state="unknown", detail="killed", ts=920)); b = self.brief(v)
        self.assertEqual((b["other"], b["lost"], b["stuck"][0]), (("settled", "1/2", "earlier run: reply accepted"), ("failed", "1/2", "earlier run: boom"), "HELD")); self.assertEqual((v["progress"], v["counts"]), ("2 of 5 runnable lines finished", [("1 paid", "paid"), ("1 held", "held"), ("3 not run", "not run")]))      # what is held may still cost something
    def test_figures_of_the_whole_ledger_say_so(self):
        v = self.later_run(); notes = [ps[0][0] for ps, standing in v["info"] if standing]; self.assertEqual(v["metrics"][:2], [("SETTLED MAX", "1.0 FLOP", "", False), ("CAP", "4/7", "opened in all", False)])
        self.assertEqual(notes[:2], ["SETTLED MAX adds the offer minimums of all runs. It is not the bill.", "CAP counts all runs, failed and held lines too. A refusal does not."])
        v = self.state("offers"); self.assertEqual(v["metrics"][1][2], "opened"); paid = lambda at: [dict(line=f"p{i}", ts=at + i, end_ts=at + i + 240) for i in range(2)]
        for at, start, want in ((7000, 1, ""), (7000, 50000, ", earlier runs too"), (50001, 50000, ", earlier runs too")):         # a longer history is a better guess, but it is named
            self.assertEqual([x for x in self.later_run(*paid(at), dict(line="p2", ts=at, end_ts=at + 240), *([dict(line="p3", ts=8000, end_ts=8240)] if at > start > 1 else []), started_ts=start)["insights"] if "Settled" in x], [f"Settled in 4 min typical, 4 min slowest ({4 if at > start > 1 else 3} sessions{want})."])
    def test_between_sessions_needs_a_session_in_this_run(self):
        for st, want in ((dict(phase="reading_offers", note="reading signed offers"), "STARTING"), (dict(phase="between", note="done", line="rewrite"), "BETWEEN SESSIONS")): self.assertEqual(self.f.doing(self.later_run(**st)), want)
        self.assertEqual(self.f.doing(self.later_run(dict(line="summary", ts=50010, end_ts=50050), phase="reading_offers", note="reading signed offers", line="translation")), "BETWEEN SESSIONS")
    def test_clock_icon(self):
        import unicodedata
        with unittest.mock.patch.dict(os.environ):
            os.environ.pop("FLOPONCE_ICONS", None); v = self.session(); top = lambda: self.text(v)[0]; self.assertTrue(top().endswith(" ◷ " + v["clock"]))
            for name, icon in self.f.ICONS.items():
                os.environ["FLOPONCE_ICONS"] = name.upper(); self.assertTrue(top().endswith(f" {icon} {v['clock']}" if icon else f"  {v['clock']}")); self.assertEqual(len(top()), 112)
                self.assertNotIn(unicodedata.east_asian_width(icon or " "), "WF")                                    # one column wide
                self.assertTrue(self.f.plain(v, 113)[0].endswith("  " + v["clock"]))                                  # the plain view has none
            os.environ["FLOPONCE_ICONS"] = "typo"; self.assertTrue(top().endswith(" ◷ " + v["clock"]))
    def test_every_style_has_a_colour(self):
        stopped = self.f.view(self.snap([dict(line="a", state="failed"), dict(line="b", state="opening")], dict(phase="stopped", cap=2, tries=3, fee=9, max_fee=1)))
        used = {st for v in (self.session(), self.session(mode="watch"), stopped) for ps in self.f.screen(v, 112) for _, st in ps} - {""}
        self.assertLessEqual({"dot", "tile@run", "red", "RED"}, used); self.assertLessEqual({st.partition("@")[0] for st in used} - {""}, set(self.f.SGR)); self.assertIn("@run", used)
        if HAVE_RICH:
            sys.path.insert(0, os.path.dirname(TOOL)); import floponce_ui
            for style, _ in floponce_ui.STYLE.values(): 
                self.assertEqual({k for k in style if "@" not in k}, set(self.f.SGR) | {""})
                for v in (self.session(), self.state("wallet"), self.state("fee"), self.with_channels("session")[0]): self.assertLessEqual({st for ps in self.f.screen(v, 112, links=True) for _, st in ps}, set(style))     # the tinted ones too
    @unittest.skipUnless(HAVE_RICH, "rich is not installed (optional)")
    def test_rich_colours_per_terminal(self):
        from rich.console import Console
        sys.path.insert(0, os.path.dirname(TOOL)); import floponce_ui
        for system, has, has_not in (("truecolor", ["48;2;10;14;19", "38;2;233;236;241", "38;2;42;53;66"], []), ("256", ["48;5;233", "38;5;255", "38;5;237"], ["48;2;", "38;2;"]),
                                     ("standard", ["33", "36"], ["48;", "38;", "\x1b[1;33m"]), ("truecolor", [], ["38;", "48;", ";3", "[3", "[4"])):
            plain_ = not has; seen = []
            for name in self.STATES:
                for w, h in ((60, 17), (80, 24), (100, 30), (112, 40), (132, 28), (132, 66), (204, 60)):
                    c = Console(file=io.StringIO(), width=w, height=h, color_system=system, force_terminal=True, no_color=plain_)
                    c.print(floponce_ui.frame(lambda w_, h_: self.f.screen(self.state(name), w_ - 1, h_ - 1), c)); out = c.file.getvalue(); seen.append(out)
                    rows = re.sub(r"\x1b\[[\d;]*m", "", out).split("\n")[:-1]; at = (system, plain_, name, w, h)
                    self.assertLess(len(rows), h, at); self.assertEqual(len({len(r) for r in rows}), 1, at); self.assertLess(len(rows[0]), w, at)       # one even block
                    self.assertTrue(all(r.startswith("  ") for r in rows) if w >= 100 and system != "standard" and not plain_ else any(r[0] != " " for r in rows), at)
            for x in has: self.assertIn(x, "".join(seen), system)
            for x in has_not: self.assertNotIn(x, "".join(seen), (system, plain_))
    @unittest.skipUnless(HAVE_RICH, "rich is not installed (optional)")
    def test_rich_draws_every_state(self):
        from rich.console import Console
        sys.path.insert(0, os.path.dirname(TOOL)); import floponce_ui
        for name in self.STATES:
            for w, h in ((60, 16), (80, 23), (112, 52), (200, 60)):
                lines = self.f.screen(self.state(name), w, h); c = Console(file=io.StringIO(), width=w + 1, color_system=None); c.print(floponce_ui.render(lines))
                self.assertEqual([l.rstrip() for l in c.file.getvalue().splitlines()], ["".join(t for t, _ in ps).rstrip() for ps in lines], (name, w, h))
    @unittest.skipUnless(HAVE_RICH, "rich is not installed (optional)")
    def test_rich_renderer(self):
        from rich.console import Console
        sys.path.insert(0, os.path.dirname(TOOL)); import floponce_ui
        st = dict(phase="in_session", pid=os.getpid(), started_ts=1, line="a", miner="5MinerAb", escrow=1.0, cap=20, tries=3,
                  duration=1200, model="qwen/qwen3-14b", lines=json.dumps([{"id": "a", "guard": None}, {"id": "[bold]b", "guard": None}]))
        v = self.f.view(self.snap([dict(line="a", state="opening", end_ts=None, completion_tokens=None)], st, live="LIVE"), "watch")
        c = Console(file=io.StringIO(), width=113, color_system=None); c.print(floponce_ui.render(self.f.screen(v, 112))); out = c.file.getvalue()
        for label in ("READ-ONLY: SPENDS NOTHING", "LIVE  pid ok", "a in session on 5MinerAb", "One step: open, serve, settle. No progress shows until the CLI exits.", "not settled yet",
                      "SETTLED MAX adds the offer minimums. It is not the bill.", "one session at a time, not parallel lanes", "[bold]b", " q  quit", "└ OPENED "):
            self.assertIn(label, out)

if __name__ == "__main__":
    unittest.main()
